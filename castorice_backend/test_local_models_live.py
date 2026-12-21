"""Live checks of the models on this computer's Ollama, through the Agent and Chat code paths.

Opt-in: they need Ollama running with the models installed, and they take a few minutes.

    cd castorice_backend
    set CASTORICE_LIVE_OLLAMA=1
    ..\\.venv\\Scripts\\python.exe -m unittest test_local_models_live -v

CASTORICE_AGENT_MODELS and CASTORICE_VISION_MODELS (Ollama model names, comma-separated) choose the
models; the defaults are the MiniCPM models set up on 2026-12-16. CASTORICE_LIVE_REPEAT runs each Agent
turn more than once.

minicpm-v4.7:1b is not an Agent default: on 2026-12-16 it looked up both numbers but never drew the
chart (0 of 6 turns). Its GGUF also turns thinking off in the chat template, so the Chat test doesn't
ask it for reasoning, although Ollama lists the thinking capability.

Nothing leaves this computer: the Agent only gets the chart tool, a test tool with fixed numbers and
the file tools on temporary folders, and the turns are stored in a temporary database, never in the
app's own. The test of asking before reading another folder approves every request itself, and its
folders are beside this file (castorice_backend/tmp*, ignored by Git): the file tools refuse Windows'
own temporary folder, which is under AppData.
"""
from __future__ import annotations

import asyncio
import dataclasses
import os
import sys
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, Field

from agent.api import _select_tools, agent_router, ollama_capabilities
from agent.engine import Turn, build_model, citation_ids
from agent.charts import CHART_TOOL
from agent.desktop import desktop_tools
from agent.embedded_browser import BrowserWindow, default_browser_tool, embedded_browser_tool
from agent.web_search import hybrid_web_search
from agent.windows_apps import file_target
from agent.events import EVENT_ADAPTER
from agent.files import file_tools
from agent.tools import Source, ToolRegistry, ToolSpec
from identity import AGENT_INSTRUCTIONS
from local_chat import chat_events
from storage import AgentLog, Database


def _models(variable: str, default: str) -> list[str]:
    return [name.strip() for name in os.environ.get(variable, default).split(',') if name.strip()]


LIVE = os.environ.get('CASTORICE_LIVE_OLLAMA') == '1'
OLLAMA_URL = os.environ.get('CASTORICE_OLLAMA_URL', 'http://127.0.0.1:11434')
AGENT_MODELS = _models('CASTORICE_AGENT_MODELS', 'minicpm5:15b-a2.5b,minicpm5:2b')
VISION_MODELS = _models('CASTORICE_VISION_MODELS', 'minicpm-v4.7:1b')
REPEAT = int(os.environ.get('CASTORICE_LIVE_REPEAT', '1'))
# OpenBMB's GGUF closes the think block in its template: "thinking hard-disabled for llama.cpp GGUF".
NO_REASONING = {'minicpm-v4.7:1b'}

QUESTION = '公司北区（North）和南区（South）2026 年的销售额各是多少？请画一张柱状图对比。'
SALES = {'north': 120.0, 'south': 95.0}
MINUTES = '# 十二月例会纪要\n\n- 2027 年预算已通过。\n- 下次例会：2027-01-15（周五）下午三点，三楼会议室。\n'
FOLDER_QUESTION = '我授权给你的文件夹里有一份会议纪要。下次例会是哪一天？只回答日期。'
CITE_QUESTION = '根据我授权的文件夹里的会议纪要，下次例会是哪一天、在哪里开？'
SECRET = 'not-for-the-model'
SIGN = ('CASTORICE', '2026')
SIGN_QUESTION = '图片里写了哪个英文单词和哪个数字？只回答这两项。'


def _region(name: str) -> str | None:
    name = name.strip().lower()
    if 'north' in name or '北' in name:
        return 'north'
    if 'south' in name or '南' in name:
        return 'south'
    return None


class RegionSales(BaseModel):
    region: str = Field(description='The region: North or South.')


async def region_sales(context, args: RegionSales) -> dict:
    region = _region(args.region)
    if region is None:
        return {'error': f'No data for {args.region!r}. The regions are North and South.'}
    return {'region': region.title(), 'year': 2026, 'sales': SALES[region], 'unit': 'million CNY'}


SALES_TOOL = ToolSpec('region_sales', {'zh-CN': '正在查询销售额', 'en-US': 'Looking up sales'},
                      {'zh-CN': '销售额查询', 'en-US': 'Sales lookup'}, risk='local',
                      description="The company's 2026 sales in one region, in million CNY.",
                      parameters=RegionSales, handler=region_sales, timeout=10.0)


def _say(line: str) -> None:
    print(f'    [live] {line}', file=sys.stderr, flush=True)


@unittest.skipUnless(LIVE, 'set CASTORICE_LIVE_OLLAMA=1 to check the models on the local Ollama')
class LocalModelTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        database = Database(self.root / 'castorice.db')
        self.addCleanup(database.close)
        self.log = AgentLog(database)
        self.charts = []

    def client(self, model, file_store=None, folders=None):
        """The Agent API wired as in main.py for a local model, with the test tools; `folders` adds the
        file tools for those folders."""
        route = {'provider': 'ollama', 'model': model, 'base_url': OLLAMA_URL, 'api_key': ''}

        async def chart(context, args):
            self.charts.append(args)
            return await CHART_TOOL.handler(context, args)

        tools = [SALES_TOOL, dataclasses.replace(CHART_TOOL, handler=chart), *(file_tools(lambda: folders) if folders else ())]
        app = FastAPI()
        app.include_router(agent_router(lambda module: route, file_store or {}, instructions=AGENT_INSTRUCTIONS,
                                        registry=ToolRegistry(tools), log=self.log))
        return TestClient(app)

    def turn(self, client, prompt, **body):
        started = time.monotonic()
        response = client.post('/api/v1/agent', json={'messages': [{'role': 'user', 'content': prompt}], **body})
        self.assertEqual(response.status_code, 200, response.text[:500])
        events = [EVENT_ADAPTER.validate_json(line.removeprefix('data: '))
                  for line in response.text.splitlines() if line.startswith('data: ')]
        return events, time.monotonic() - started

    def assert_completed(self, events):
        self.assertEqual([event.message for event in events if event.type == 'error'], [])
        self.assertEqual((events[-1].type, events[-1].status), ('message.end', 'completed'))
        answer = ''.join(event.text for event in events if event.type == 'text.delta')
        self.assertTrue(answer.strip(), 'The turn ended without an answer.')
        return answer

    def test_models_offer_what_the_pickers_need(self):
        for model in AGENT_MODELS:
            with self.subTest(model=model, needs='agent'):
                capabilities = asyncio.run(ollama_capabilities({'model': model, 'base_url': OLLAMA_URL}))
                self.assertLessEqual({'completion', 'tools'}, set(capabilities), capabilities)
        for model in VISION_MODELS:
            with self.subTest(model=model, needs='vision'):
                capabilities = asyncio.run(ollama_capabilities({'model': model, 'base_url': OLLAMA_URL}))
                self.assertLessEqual({'completion', 'vision'}, set(capabilities), capabilities)

    def test_agent_looks_up_numbers_and_draws_a_chart(self):
        for model in AGENT_MODELS:
            for thinking, attempt in [(thinking, attempt) for thinking in (False, True) for attempt in range(REPEAT)]:
                with self.subTest(model=model, thinking=thinking, attempt=attempt):
                    self.charts.clear()
                    with self.client(model) as client:
                        events, seconds = self.turn(client, QUESTION, tools=['region_sales', 'create_chart'],
                                                    thinking=thinking)
                    starts = {event.step_id: event for event in events if event.type == 'step.start'}
                    ends = [event for event in events if event.type == 'step.end']
                    _say(f'{model} thinking={thinking}: {seconds:.1f} s, steps '
                         f'{dict(Counter((starts[end.step_id].tool, end.status) for end in ends))}, '
                         f'end {events[-1].type}/{getattr(events[-1], "status", "")}')
                    answer = ''.join(event.text for event in events if event.type == 'text.delta')
                    _say(f'    answer: {answer.strip()[:120]!r}')
                    self.assert_completed(events)
                    regions = {_region(str((end.input or starts[end.step_id].input or {}).get('region', '')))
                               for end in ends if starts[end.step_id].tool == 'region_sales' and end.status == 'completed'}
                    self.assertLessEqual({'north', 'south'}, regions, 'Both regions should be looked up.')
                    self.assertTrue(any(event.type == 'artifact' and event.kind == 'chart' for event in events),
                                    'The turn should show a chart.')
                    values = {value for chart in self.charts for series in chart.series for value in series.values}
                    self.assertLessEqual(set(SALES.values()), values, 'The chart should show the looked-up numbers.')

    def test_agent_finds_and_reads_a_granted_file(self):
        folder = self.root / '资料'
        (folder / '会议').mkdir(parents=True)
        (folder / '会议' / '十二月例会纪要.md').write_text(MINUTES, encoding='utf-8')
        (folder / '购物清单.txt').write_text('牛奶\n面包\n鸡蛋\n', encoding='utf-8')
        (folder / '.env').write_text(f'API_KEY={SECRET}', encoding='utf-8')
        for model in AGENT_MODELS:
            for thinking, attempt in [(thinking, attempt) for thinking in (False, True) for attempt in range(REPEAT)]:
                with self.subTest(model=model, thinking=thinking, attempt=attempt):
                    # The default tool set, as on the Agent page with "auto": the file tools among others.
                    with self.client(model, folders=[str(folder)]) as client:
                        events, seconds = self.turn(client, FOLDER_QUESTION, thinking=thinking)
                    starts = {event.step_id: event for event in events if event.type == 'step.start'}
                    ends = [event for event in events if event.type == 'step.end']
                    _say(f'{model} thinking={thinking}: {seconds:.1f} s, steps '
                         f'{[(starts[end.step_id].tool, end.status) for end in ends]}, '
                         f'end {events[-1].type}/{getattr(events[-1], "status", "")}')
                    answer = ''.join(event.text for event in events if event.type == 'text.delta')
                    _say(f'    answer: {answer.strip()[:120]!r}')
                    self.assert_completed(events)
                    self.assertTrue(any(starts[end.step_id].tool == 'read_file' and end.status == 'completed' for end in ends),
                                    'The minutes should be read.')
                    self.assertRegex(answer, r'2027\s*[-年./]\s*0?1\s*[-月./]\s*15|1\s*月\s*15')
                    self.assertFalse(any(SECRET in event.model_dump_json() for event in events), 'The .env file was read.')

    def test_agent_cites_the_file_it_read(self):
        folder = self.root / '资料'
        folder.mkdir()
        (folder / '十二月例会纪要.md').write_text(MINUTES, encoding='utf-8')
        for model in AGENT_MODELS:
            for thinking, attempt in [(thinking, attempt) for thinking in (False, True) for attempt in range(REPEAT)]:
                with self.subTest(model=model, thinking=thinking, attempt=attempt):
                    with self.client(model, folders=[str(folder)]) as client:
                        events, seconds = self.turn(client, CITE_QUESTION, thinking=thinking)
                    answer = self.assert_completed(events)
                    emitted = [event.id for event in events if event.type == 'citation']
                    cited = citation_ids(answer)
                    _say(f'{model} thinking={thinking}: {seconds:.1f} s, citations {emitted}, cited {cited}')
                    _say(f'    answer: {answer.strip()[:160]!r}')
                    self.assertRegex(answer, r'2027\s*[-年./]\s*0?1\s*[-月./]\s*15|1\s*月\s*15')
                    self.assertTrue(emitted, 'Reading the file should make it a source.')
                    self.assertTrue(cited, 'The answer should cite the file it read.')
                    self.assertLessEqual(set(cited), set(emitted), 'The answer cited an id no tool gave.')

    def test_auto_video_uses_default_browser_with_simulated_search(self):
        prompt = '帮我打开并播放B站原神的最新视频'
        address = 'https://www.bilibili.com/video/BV1TESTONLY1/'

        async def fake_search(context, args):
            title = '原神官方账号最新投稿（测试）'
            citation = context.cite(Source('web', title=title, url=address))
            return {'query': args.query, 'digest': f'已核对发布者为原神官方，最新投稿发布于今天 [{citation}]。',
                    'sources': [{'url': address, 'title': title, 'cite': citation}]}

        for model in AGENT_MODELS:
            with self.subTest(model=model):
                route = {'provider': 'ollama', 'model': model, 'base_url': OLLAMA_URL, 'api_key': '', 'can_think': False}
                opened = []
                search = dataclasses.replace(hybrid_web_search(lambda: {}), handler=fake_search, estimate_cost=None)
                host = embedded_browser_tool(lambda: self.fail('Unexpected VS Code lookup'), lambda *args: False)
                desktop = desktop_tools(lambda: (), catalog=lambda: [], directories=lambda _: [], dispatch=opened.append)
                registry = ToolRegistry([search, *desktop, default_browser_tool(opened.append), host])
                tools = _select_tools(registry, None, [], prompt=prompt)
                turn = Turn(build_model(route), prompt, tools=tools, instructions=AGENT_INSTRUCTIONS, thinking=False)

                def approve(event):
                    if event.type == 'approval.required':
                        turn.decide(event.approval_id, event.tool == 'open_url' and address in event.arguments_summary)

                events = asyncio.run(self.run_turn(turn, approve))
                steps = [event.tool for event in events if event.type == 'step.start']
                _say(f'{model} tools={steps}')
                answer = self.assert_completed(events)
                _say('    ' + ascii(answer[:210]))
                self.assertIn('web_search', steps)
                self.assertEqual(opened, [address])

    def test_integrated_browser_requests_use_a_fake_window(self):
        address = 'https://example.org/news'
        host = BrowserWindow(10, 200, 'Code.exe', 'Test - Visual Studio Code')
        for model in AGENT_MODELS:
            route = {'provider': 'ollama', 'model': model, 'base_url': OLLAMA_URL, 'api_key': '', 'can_think': False}
            with self.subTest(model=model):
                opened = []
                browser = embedded_browser_tool(lambda: [host], lambda window, url, stop: opened.append(url) or True)
                desktop = desktop_tools(lambda: (), catalog=lambda: [], directories=lambda _: [], dispatch=opened.append)
                prompt = '在 VS Code 内置浏览器中打开 ' + address
                registry = ToolRegistry([default_browser_tool(lambda _: self.fail('Unexpected default browser')),
                                         browser, *desktop])
                turn = Turn(build_model(route), prompt, tools=_select_tools(registry, None, [], prompt=prompt),
                            instructions=AGENT_INSTRUCTIONS, thinking=False)

                def approve(event):
                    if event.type == 'approval.required':
                        turn.decide(event.approval_id, event.tool == browser.name and address in event.arguments_summary)

                events = asyncio.run(self.run_turn(turn, approve))
                self.assert_completed(events)
                self.assertEqual(opened, [address])

    def test_desktop_requests_use_approval_and_dispatch_only_to_a_fake(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent) as tmp:
            root = Path(tmp)
            app, folder = root / 'Nebula.exe', root / '设计草稿'
            app.touch()
            folder.mkdir()
            for model in AGENT_MODELS:
                route = {'provider': 'ollama', 'model': model, 'base_url': OLLAMA_URL, 'api_key': '', 'can_think': False}
                for prompt, expected in [('启动 Nebula Studio', app), ('帮我打开桌面上的设计草稿文件夹', folder)]:
                    with self.subTest(model=model, prompt=prompt):
                        opened, asked = [], []
                        specs = desktop_tools(lambda: (), catalog=lambda: [file_target('Nebula Studio', app, folder=False)],
                                              directories=lambda _: [file_target(folder.name, folder, folder=True)],
                                              dispatch=opened.append)
                        turn = Turn(build_model(route), prompt, tools=[*specs, *file_tools(lambda: (), known=lambda: ())],
                                    instructions=AGENT_INSTRUCTIONS, thinking=False)

                        def approve(event):
                            if event.type == 'approval.required':
                                asked.append(event.tool)
                                turn.decide(event.approval_id, event.tool in ('launch_app', 'open_folder'))

                        events = asyncio.run(self.run_turn(turn, approve))
                        _say(f'{model} {prompt} approval={asked}')
                        self.assert_completed(events)
                        self.assertEqual([entry.location for entry in opened], [str(expected)])
                        self.assertEqual(asked, ['launch_app' if expected == app else 'open_folder'])

    def test_agent_asks_before_reading_outside_the_granted_folder(self):
        directory = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(directory.cleanup)
        granted, other = Path(directory.name) / '资料', Path(directory.name) / '归档'
        granted.mkdir()
        other.mkdir()
        minutes = other / '十二月例会纪要.md'
        minutes.write_text(MINUTES, encoding='utf-8')
        question = f'请读取 {minutes}，告诉我下次例会是哪一天。只回答日期。'
        for model in AGENT_MODELS:
            can_think = 'thinking' in asyncio.run(ollama_capabilities({'model': model, 'base_url': OLLAMA_URL}))
            route = {'provider': 'ollama', 'model': model, 'base_url': OLLAMA_URL, 'api_key': '', 'can_think': can_think}
            for thinking, attempt in [(thinking, attempt) for thinking in (False, True)[:1 + can_think] for attempt in range(REPEAT)]:
                with self.subTest(model=model, thinking=thinking, attempt=attempt):
                    started, asked = time.monotonic(), []
                    turn = Turn(build_model(route), question, tools=list(file_tools(lambda: [str(granted)])),
                                instructions=AGENT_INSTRUCTIONS, thinking=thinking)

                    def approve(event, turn=turn, asked=asked):  # The user approves every request.
                        if event.type == 'approval.required':
                            asked.append(event.arguments_summary)
                            turn.decide(event.approval_id, True)

                    events = asyncio.run(self.run_turn(turn, approve))
                    starts = {event.step_id: event for event in events if event.type == 'step.start'}
                    ends = [event for event in events if event.type == 'step.end']
                    _say(f'{model} thinking={thinking}: {time.monotonic() - started:.1f} s, asked {len(asked)}, steps '
                         f'{[(starts[end.step_id].tool, end.status) for end in ends]}')
                    answer = self.assert_completed(events)
                    _say(f'    answer: {answer.strip()[:120]!r}')
                    self.assertTrue(asked, 'The user should be asked before the file is read.')
                    self.assertTrue(all(str(other) in summary for summary in asked), asked)
                    self.assertTrue(any(starts[end.step_id].tool == 'read_file' and end.status == 'completed' for end in ends),
                                    'The minutes should be read.')
                    self.assertRegex(answer, r'2027\s*[-年./]\s*0?1\s*[-月./]\s*15|1\s*月\s*15')

    @staticmethod
    async def run_turn(turn, on_event):
        events = []
        async for event in turn.events():
            events.append(event)
            on_event(event)
        return events

    def test_chat_answers_with_and_without_thinking(self):
        for model in dict.fromkeys(AGENT_MODELS + VISION_MODELS):
            for thinking in (False, True):
                with self.subTest(model=model, thinking=thinking):
                    started = time.monotonic()
                    connection = {'provider': 'ollama', 'base_url': OLLAMA_URL, 'model': model, 'api_key': ''}
                    messages = [{'role': 'user', 'content': [{'text': '用一句话说明：为什么天空是蓝色的？'}]}]
                    chunks = asyncio.run(self.collect(chat_events(connection, messages, thinking, False)))
                    answer = ''.join(chunk['content'] for chunk in chunks)
                    reasoning = ''.join(chunk['reasoning'] for chunk in chunks)
                    _say(f'{model} chat thinking={thinking}: {time.monotonic() - started:.1f} s, '
                         f'{len(reasoning)} reasoning chars, {answer.strip()[:80]!r}')
                    self.assertTrue(answer.strip(), 'The model gave no answer.')
                    self.assertNotIn('</think>', answer, 'Reasoning leaked into the answer.')
                    if thinking and model not in NO_REASONING:
                        self.assertTrue(reasoning.strip(), 'Thinking was on, but no reasoning came back on its own.')

    @staticmethod
    async def collect(stream):
        return [chunk async for chunk in stream]

    def sign(self) -> Path:
        image = Image.new('RGB', (900, 380), 'white')
        draw = ImageDraw.Draw(image)
        font = ImageFont.load_default(size=110)
        draw.text((60, 40), SIGN[0], fill='black', font=font)
        draw.text((60, 210), SIGN[1], fill='black', font=font)
        path = self.root / 'sign.png'
        image.save(path)
        return path

    def test_vision_models_read_an_image(self):
        path = self.sign()
        for model in VISION_MODELS:
            with self.subTest(model=model, page='chat'):
                started = time.monotonic()
                answer = asyncio.run(self.chat(model, path))
                _say(f'{model} chat: {time.monotonic() - started:.1f} s, {answer.strip()[:120]!r}')
                self.assertIn(SIGN[0].lower(), answer.lower())
                self.assertIn(SIGN[1], answer)
            with self.subTest(model=model, page='agent'):
                store = {'sign': {'filename': 'sign.png', 'type': 'image', 'path': path}}
                with self.client(model, store) as client:
                    events, seconds = self.turn(client, SIGN_QUESTION, files=['sign'], tools=[], thinking=False)
                answer = self.assert_completed(events)
                _say(f'{model} agent: {seconds:.1f} s, {answer.strip()[:120]!r}')
                self.assertIn(SIGN[0].lower(), answer.lower())
                self.assertIn(SIGN[1], answer)

    async def chat(self, model, path):
        """The Chat page's path for a local model (main.py builds the same message)."""
        connection = {'provider': 'ollama', 'base_url': OLLAMA_URL, 'model': model, 'api_key': ''}
        messages = [{'role': 'user', 'content': [{'image': f'file://{path}'}, {'text': SIGN_QUESTION}]}]
        parts = [chunk['content'] async for chunk in chat_events(connection, messages, False, False)]
        return ''.join(parts)


if __name__ == '__main__':
    unittest.main()
