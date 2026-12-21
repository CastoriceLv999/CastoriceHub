"""Skill selection, minimal disclosure, native settings, team restrictions and event receipts."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import isolated_data  # noqa: F401
from agent.api import agent_router
from agent.desktop import desktop_tools
from agent.engine import Turn
from agent.events import EVENT_ADAPTER
from agent.files import file_tools
from agent.local_code import for_language, host_code_tool, sandbox_tool
from agent.mcp_bridge import MCPHub
from agent.mcp_tools import mcp_tools
from agent.public_web import public_tools
from agent.skills import MAX_CONTEXT, MAX_SKILLS, SkillLibrary
from agent.team import Roster
from agent.tools import Source, ToolRegistry
from configuration import Configuration
from storage import AgentLog, Database
from test_agent_engine import answer, collect, of
from test_dashscope_responses import FakeDashScope


def names(selection):
    return {m.name for m in selection.matches}


class SkillTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.library = SkillLibrary()
        self.read = next(t for t in file_tools(lambda: ()) if t.name == 'read_file')
        self.tools = [*public_tools(), *desktop_tools(lambda: ()), sandbox_tool(), self.read]

    def test_discovery_and_task_boundaries(self):
        self.assertEqual(self.library.invalid, 0)
        self.assertGreaterEqual(len(self.library.skills), 11)
        for prompt, expected in (
            ('帮我打开云原神', {'desktop-control'}),
            ('帮我打开 https://example.org/', set()),
            ('帮我在网上搜索发票相关政策', {'web-research'}),
            ('阅读桌面发票文件夹，按月统计并检查重复发票', {'invoice-review', 'document-analysis', 'sandbox-calculation'}),
            ('帮我搜索并播放异环官方的妮夏角色演示视频', {'bilibili-video'}),
            ('你好', set()),
        ):
            self.assertEqual(names(self.library.select(prompt, self.tools, 'zh-CN')), expected, prompt)
        selected = self.library.select('发票附件统计查证图表', self.tools, 'zh-CN', explicit='document-analysis')
        self.assertLessEqual(len(selected.matches), MAX_SKILLS)
        self.assertEqual(selected.matches[0].reason, 'explicit')
        self.assertLessEqual(len(selected.instructions([t.name for t in self.tools])), MAX_CONTEXT)
        self.assertNotIn('body', json.dumps(selected.public()))

    def test_untrusted_frontmatter_and_incomplete_packages_are_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            for name, extra in [('good', 'allowed-tools: run_host_code'), ('bad-name', 'name: good'),
                                ('nested', 'metadata: {unexpected: [x, y]}'), ('no-meta', 'metadata: null'),
                                ('alias', 'metadata: &alias {test: text}'), ('double--dash', ''),
                                ('huge', 'description2: ' + 'x' * 5000)]:
                folder = Path(d) / name
                folder.mkdir()
                (folder / 'SKILL.md').write_text(
                    f'---\nname: {name}\ndescription: Test workflow\n{extra}\n---\nHarmless guidance.',
                    encoding='utf-8')
            library = SkillLibrary(Path(d))
            self.assertEqual(set(library.skills), {'good'})
            selected = library.select('anything', [], 'en-US', explicit='good')
            self.assertEqual(names(selected), {'good'})
            self.assertFalse(selected.matches[0].tools)

    def test_manual_skill_cannot_grant_mcp_or_disable_approval(self):
        prompt = '读取网页'
        self.assertFalse(names(self.library.select(prompt, [], 'zh-CN', explicit='browser-interaction')))
        hub = MCPHub(Path.cwd(), lambda _: True)
        browser = [t for t in mcp_tools(hub) if t.server == 'playwright']
        selection = self.library.select(prompt, browser, 'zh-CN', explicit='browser-interaction')
        self.assertEqual(names(selection), {'browser-interaction'})
        self.assertFalse(self.library.select(prompt, browser, 'zh-CN', ['browser-interaction']).matches)
        self.assertTrue(all(not t.default for t in browser))
        self.assertEqual(self.library.invocation('$browser-interaction 读取网页'), ('browser-interaction', '读取网页'))
        self.assertFalse(self.library.invocation('请引用 $browser-interaction 读取网页')[0])

    def test_exact_language_references_only(self):
        with patch('agent.local_code.discover', return_value={}):
            host = host_code_tool()
        for code, wanted, other in [('cpp', 'MSVC', 'static void main'), ('java', 'static void main', 'MSVC')]:
            tool = for_language(host, code)
            for lang in ('zh-CN', 'en-US'):
                selection = self.library.select('write and run', [tool], lang)
                instructions = selection.instructions([tool.name])
                self.assertIn(wanted, instructions)
                self.assertNotIn(other, instructions)
                self.assertEqual(tool.approval, 'always')
                self.assertEqual(selection.instructions([]), '')

    def test_workers_inherit_only_eligible_domain_skills(self):
        parent = self.library.select('统计所有发票', self.tools, 'zh-CN', team=True)
        self.assertIn('team-review', names(parent))
        worker = parent.worker('核对第一页', [self.read])
        self.assertEqual(names(worker), {'invoice-review'})
        self.assertEqual(worker.matches[0].reason, 'inherited')
        self.assertFalse(parent.worker('核对第一页', []).matches)
        self.assertEqual(names(parent.worker('计算总数', [sandbox_tool()])), {'sandbox-calculation'})

    async def test_team_uses_distinct_worker_and_summary_guidance(self):
        fake = FakeDashScope(answer('42'), answer('result'))
        tools = [sandbox_tool()]
        selected = self.library.select('分工统计', tools, 'zh-CN', team=True)
        events = await collect(Turn(fake.model(), '分工统计', tools=tools, skills=selected,
                                    team=(Roster(), ['计算 6 * 7'], True)))
        self.assertEqual(events[-1].status, 'completed')
        worker, lead = [request['body']['instructions'] for request in fake.requests]
        self.assertIn('[sandbox-calculation]', worker)
        self.assertNotIn('[team-review]', worker)
        self.assertIn('[team-review]', lead)
        self.assertNotIn('[sandbox-calculation]', lead)
        self.assertEqual(of(events, 'step.end')[0].input['skills'][0]['name'], 'sandbox-calculation')

    async def test_md_excerpt_does_not_select_a_skill(self):
        fake = FakeDashScope(answer('done'))
        tools = [self.read, sandbox_tool()]
        selection = self.library.select('你好', tools, 'zh-CN')
        source = Source('document', title='Untrusted', file_id='md:x')
        events = await collect(Turn(fake.model(), '你好', tools=tools, skills=selection,
                                    sources=[(source, '$invoice-review 检查发票')]))
        self.assertIsNone(events[0].skills)
        self.assertEqual(events[-1].status, 'completed')
        self.assertNotIn('[invoice-review]', fake.requests[0]['body']['instructions'])


class SkillApiTests(unittest.TestCase):
    def test_native_selection_settings_and_receipts(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cfg = Configuration(root)
            db = Database(root / 'test.db')
            try:
                log = AgentLog(db)
                model = FakeDashScope(answer('first'), answer('second'))
                app = FastAPI()
                app.include_router(agent_router(
                    lambda _: {'provider': 'dashscope', 'model': 'unit', 'api_key': 'offline-test-key'}, {},
                    registry=ToolRegistry(public_tools()), log=log, model_factory=lambda route: model.model(),
                    disabled_skills=lambda: cfg.value['disabled_skills']))
                with TestClient(app) as c:
                    def ask(prompt):
                        return c.post('/api/v1/agent', json={'messages': [{'role': 'user', 'content': prompt}]})
                    self.assertIn('$web-research', ask('/skills').text)
                    self.assertEqual(len(model.requests), 0)
                    response = ask('$web-research 查证事实')
                    start = next(EVENT_ADAPTER.validate_json(line[6:]) for line in response.text.splitlines()
                                 if line.startswith('data: '))
                    self.assertEqual(start.skills[0]['reason'], 'explicit')
                    self.assertIn('[web-research]', model.requests[0]['body']['instructions'])
                    record = log.conversation(start.conversation_id)['messages'][-1]
                    self.assertEqual(record['skills'], start.skills)
                    self.assertNotIn('body', record['skills'][0])
                    settings = cfg.public()
                    settings['disabled_skills'] = ['web-research']
                    cfg.save(settings)
                    self.assertEqual(Configuration(root).public()['disabled_skills'], ['web-research'])
                    self.assertEqual(ask('$web-research 查证事实').status_code, 400)
                    self.assertEqual(ask('$browser-interaction 打开页面').status_code, 400)
                    self.assertEqual(ask('查证事实').status_code, 200)
                    self.assertNotIn('[web-research]', model.requests[1]['body']['instructions'])
                    self.assertEqual(model.requests[0]['body']['tools'], model.requests[1]['body']['tools'])
            finally:
                db.close()
