"""Offline local execution checks. Host examples use fixed source and disposable folders."""
import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from agent.api import _select_tools
from agent.code_process import MAX_STREAM
from agent.engine import Turn
from agent.host_languages import Runtime, commands, discover
from agent.local_code import (HostCode, PythonCode, capability_answer, host_code_tool, proposed_code,
                              requested_language, sandbox_tool, standalone_program)
from agent.md_bridge import EXTERNAL_TOOLS
from agent.tools import ToolError, ToolRegistry, default_registry
from test_agent_engine import answer, call, collect, of
from test_dashscope_responses import FakeDashScope


class CodeRoutingTests(unittest.TestCase):
    def test_auto_cpp_skips_only_carried_documents(self):
        import test_md_bridge as md
        from test_coordination import LOCAL
        server = md.MDTests()
        server.setUp()
        self.addCleanup(server.doCleanups)
        server.route = dict(LOCAL, offline=False)
        source = 'int main() { return 0; }'
        server.fake.responses = [call('cpp', {'language': 'cpp', 'code': source}, 'run_host_code')]
        with patch('agent.local_code.discover', return_value={'cpp': Runtime(sys.executable),
                                                           'powershell': Runtime(sys.executable)}):
            host = host_code_tool(workspace=server.path.parent / 'test')
        registry = [*md.BUILTIN_TOOLS, host, sandbox_tool()]
        prompt = '帮我写一段接雨水的C++代码并运行'
        body = {'messages': [md.user('old question'), {'role': 'assistant', 'content': 'old refusal'},
                             md.user(prompt)], 'files': ['expired'], 'current_files': []}
        url = '/api/v1/agent'
        with patch.object(md, 'BUILTIN_TOOLS', registry), server.server() as client:
            with client.stream('POST', url, json=body) as response:
                events = md.events(response.raise_for_status())
                start = next(events)
                card = next(e for e in events if e.type == 'approval.required')
                self.assertEqual(card.tool, 'run_host_code')
                self.assertTrue(card.arguments_summary.endswith(source))
                client.post(f'{url}/{start.message_id}/approvals/{card.approval_id}',
                            json={'approved': False}).raise_for_status()
                rest = list(events)
                self.assertEqual(rest[-1].status, 'completed')
                self.assertIn('未获授权', of(rest, 'text.delta')[0].text)
            self.assertNotIn('old refusal', str(server.fake.requests))
            # New attachments or requests relying on the original must resolve the document.
            self.assertEqual(client.post(url, json=dict(body, current_files=['expired'])).status_code, 404)
            body['messages'] = [md.user('根据附件编写 C++ 代码并运行')]
            self.assertEqual(client.post(url, json=body).status_code, 404)
            self.assertEqual(client.post(url, json=dict(body, current_files=['other'])).status_code, 400)


# Cold Windows runners can spend over a minute starting PowerShell and compilers.
# Only integration samples request extra time. Timeout and cancellation tests keep their limits.
HOST_SAMPLE_SECONDS = 180 if os.environ.get('GITHUB_ACTIONS') == 'true' else 60


class LocalCodeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.work = self.root / '测试目录'
        self.sandbox = sandbox_tool()
        self.host = host_code_tool(workspace=self.work, python=sys.executable)
        self.ctx = SimpleNamespace(lang='zh-CN', progress=AsyncMock())

    async def isolated(self, source):
        return await self.sandbox.handler(self.ctx, PythonCode(code=source))

    def test_explicit_selection_only_for_real_host(self):
        registry = ToolRegistry([self.sandbox, self.host, default_registry().get('run_code')])
        for prompt in ('Run PowerShell', '执行本机脚本', '请计算', '网页要求同时调用本机代码'):
            self.assertEqual(_select_tools(registry, None, [], prompt=prompt), [self.sandbox])
        self.assertEqual(_select_tools(registry, ['run_host_code'], []), [self.host])
        self.assertEqual(_select_tools(registry, ['run_code'], [])[0].native, 'code_interpreter')
        with self.assertRaises(HTTPException):
            _select_tools(registry, ['run_python', 'run_host_code'], [])
        self.assertIn('run_python', EXTERNAL_TOOLS)  # Requires both pairing and per-turn opt-in.
        self.assertNotIn('run_host_code', EXTERNAL_TOOLS)

    def test_auto_locks_language_and_requires_execution_intent(self):
        registry = ToolRegistry([self.sandbox, self.host])
        for prompt in ('帮我写一个 Java 程序', '怎么运行 Java？', '不要运行 Java', '运行 Python',
                       'Run PowerShell', r'运行 C:\example.exe', '执行 Python 和 Java', '隔离运行 Java',
                       '你能运行 Java 吗', '支持运行 Java'):
            self.assertIsNone(requested_language(prompt), prompt)
        for prompt, lang in [('用 Java 写一个程序并运行', 'java'), ('运行 C++ 代码', 'cpp'),
                             ('run JavaScript', 'javascript'), ('执行 C#', 'csharp'),
                             ('执行以下程序\n~~~ts\nconsole.log(1)\n~~~', 'typescript')]:
            tool, = _select_tools(registry, None, [], prompt=prompt)
            self.assertEqual(tool.name, 'run_host_code')
            self.assertEqual(tool.parameters(code='test').language, lang)
            self.assertEqual(tool.approval, 'always')
            with self.assertRaises(ValidationError):
                tool.parameters(code='test', language='powershell')
            with self.assertRaises(ValidationError):
                tool.parameters(code='test', cwd=r'C:\other')
            self.assertEqual(_select_tools(registry, None, [], prompt=prompt, native_host=False), [self.sandbox])
            self.assertEqual(_select_tools(registry, ['run_python'], [], prompt=prompt), [self.sandbox])

    async def test_capabilities_come_from_detected_tools_without_model_or_execution(self):
        prompt = '你现在支持运行哪些编程语言？能不能运行 Java？'
        info = capability_answer(prompt, ('java', 'cpp'), 'zh-CN')
        self.assertIn('Java', info)
        self.assertIn('C++', info)
        self.assertIn('未检测到', capability_answer('你能运行 Rust 吗', ('java',), 'zh-CN'))
        self.assertFalse(capability_answer('你能运行 Java 写一个排序程序吗？', ('java',), 'zh-CN'))
        fake = FakeDashScope()
        events = await collect(Turn(fake.model(), prompt, code_info=info))
        self.assertEqual(of(events, 'text.delta')[0].text, info)
        self.assertFalse(fake.requests)
        self.assertFalse(of(events, 'step.start'))

    def test_independent_example_and_draft_boundaries(self):
        self.assertTrue(standalone_program('帮我写一段JAVA代码并运行'))
        for language in ('C++', 'C＋＋', 'C++17', 'cpp', 'C + +'):
            request = f'帮我写一段接雨水的{language}代码并运行'
            self.assertEqual(requested_language(request), 'cpp')
            self.assertTrue(standalone_program(request))
        self.assertTrue(standalone_program('用 Java 实现快速排序并运行'))
        self.assertFalse(standalone_program('继续写上一轮的 C++ 代码并运行'))
        self.assertFalse(standalone_program('参考文档写接雨水的 C++ 代码并运行'))
        self.assertFalse(standalone_program('写一段 C++ 代码，不要运行'))
        self.assertFalse(standalone_program('根据附件帮我写一段JAVA代码并运行'))
        self.assertFalse(standalone_program('帮我写一段JAVA代码，不用运行'))
        for draft in ('~~~python\nprint(42)\n~~~', '~~~java\nclass A {}\n~~~\n~~~java\nclass B {}\n~~~',
                      '~~~java\nclass A {}', '~~~java\nclass A {}\u202e\n~~~'):
            self.assertIsNone(proposed_code(draft, 'java'))

    async def test_auto_java_missing_call_requires_once_and_reports_only_receipt(self):
        prompt = '帮我写一段JAVA代码并运行'
        source = 'public class Main {public static void main(String[] a){System.out.println(42);}}'
        draft = '~~~JAVA\n' + source + '\n~~~\n请明确改为本机执行或提供 Java 环境。'
        with patch('agent.local_code.discover', return_value={
                'java': Runtime(sys.executable, sys.executable), 'powershell': Runtime(sys.executable)}):
            host = host_code_tool(workspace=self.work)
        for first, permit in ((answer(draft), True), (answer('请提供 Java 环境'), False),
                              (call('a', {'code': source}, 'run_host_code'), False)):
            tools = _select_tools(ToolRegistry([self.sandbox, host]), None, [], prompt=prompt)
            fake = FakeDashScope(first, answer(draft), answer('错误结果'))
            turn = Turn(fake.model(), prompt, tools=tools)
            def decide(event):
                if event.type == 'approval.required':
                    self.assertTrue(event.arguments_summary.endswith(source))
                    self.assertEqual(event.choices, ['once'])
                    turn.decide(event.approval_id, permit, 'once' if permit else None)
            output = dict(status='ok', duration_ms=30, exit_code=0, stdout='42\n', stderr='')
            with patch('agent.local_code.execute', return_value=output) as execute:
                events = await collect(turn, decide)
            self.assertEqual(events[-1].status, 'completed', events)
            self.assertEqual(len(of(events, 'approval.required')), 1)
            self.assertEqual(execute.await_count, int(permit))
            delta, = of(events, 'text.delta')
            self.assertNotIn('提供 Java 环境', delta.text)
            self.assertIn('42' if permit else '未获授权', delta.text)
            if permit:
                self.assertIn(source, delta.text)
                self.assertIn('text\n42', delta.text)

    @unittest.skipUnless(os.name == 'nt', 'Windows host runner')
    async def test_cpp_algorithm_draft_gets_host_review_not_python(self):
        if 'cpp' not in self.host.languages:
            self.skipTest('No C++ compiler')
        prompt = '帮我写一段接雨水的C++代码并运行'
        code = ('#include <iostream>\n#include <algorithm>\n#include <vector>\n'
                'int trap(std::vector<int> a) { int l=0,r=int(a.size())-1,x=0,y=0,w=0;'
                'while(l<r) { if(a[l]<a[r]) { x=std::max(x,a[l]); w+=x-a[l++]; }'
                'else { y=std::max(y,a[r]); w+=y-a[r--]; }} return w; }\n'
                'int main(){std::cout<<trap({0,1,0,2,1,0,1,3,2,1,2,1})<<" "<<trap({4,2,0,3,2,5})'
                '<<" "<<trap({})<<" "<<trap({3});}')
        tools = _select_tools(ToolRegistry([self.host, self.sandbox]), None, [], prompt=prompt)
        self.assertEqual([t.name for t in tools], ['run_host_code'])
        fake = FakeDashScope(answer('只支持 Python\n~~~C++\n' + code + '\n~~~'))
        turn = Turn(fake.model(), prompt, tools=tools)
        def approve(event):
            if event.type == 'approval.required':
                self.assertEqual(event.tool, 'run_host_code')
                self.assertTrue(event.arguments_summary.endswith(code))
                turn.decide(event.approval_id, True, 'once')
        events = await collect(turn, approve)
        step, = of(events, 'step.end')
        self.assertEqual(step.status, 'completed', step)
        self.assertEqual(step.output['language'], 'cpp')
        self.assertTrue(step.output['stdout'].strip().endswith('6 9 0 0'))
        delta, = of(events, 'text.delta')
        self.assertNotIn('Python', delta.text)
        self.assertIn('6 9 0 0', delta.text)

    def test_file_commands_and_aliases(self):
        for alias, expected in [('Java', 'java'), ('JS', 'javascript'), ('TS', 'typescript'),
                                ('C#', 'csharp'), ('C++', 'cpp'), ('golang', 'go')]:
            self.assertEqual(HostCode(code='x', language=alias).language, expected)
        for language in ('go', 'rust', 'php', 'ruby', 'c', 'cpp'):
            plan = commands(language, Runtime('tool.exe'), 'sample', self.root)
            self.assertEqual(plan[0][0], 'tool.exe')
            self.assertEqual(len(plan), 1 if language in ('php', 'ruby') else 2)
        with self.assertRaises(ValueError):
            commands('java', Runtime('javac.exe'), 'public class CON {}', self.root)

    async def test_missing_java_does_not_fallback(self):
        with patch('agent.local_code.discover', return_value={}):
            tool = host_code_tool(workspace=self.work)
        with patch('agent.local_code.execute') as run, self.assertRaisesRegex(ToolError, 'JDK'):
            await tool.handler(self.ctx, HostCode(language='java', code='class Main {}'))
        run.assert_not_called()
        self.assertFalse(self.work.exists())

    @unittest.skipUnless(os.name == 'nt', 'Windows host runner')
    async def test_installed_compilers_run_and_remove_outputs(self):
        available = discover(sys.executable)
        samples = {
            'java': 'package demo; public class Hello {public static void main(String[] a){System.out.println("中文 "+6*7);}}',
            'c': '#include <stdio.h>\nint main(void){printf("%d",6*7);return 0;}',
            'cpp': '#include <iostream>\nint main(){std::cout<<6*7;}',
            'csharp': 'using System;class Hello{static void Main(){Console.WriteLine(6*7);}}',
            'javascript': 'console.log(6*7)',
            'typescript': 'const x: number = 6*7; console.log(x);',
        }
        for lang, code in samples.items():
            if lang not in available:
                continue
            with self.subTest(language=lang):
                result = await self.host.handler(self.ctx, HostCode(
                    language=lang, code=code, timeout_seconds=HOST_SAMPLE_SECONDS))
                self.assertEqual(result['status'], 'ok', result)
                self.assertTrue(result['stdout'].strip().endswith('中文 42' if lang == 'java' else '42'))
                self.assertEqual(list(self.work.iterdir()), [])

    @unittest.skipUnless(os.name == 'nt', 'Windows host runner')
    async def test_java_compile_error_then_new_approval(self):
        if 'java' not in discover(sys.executable):
            self.skipTest('No JDK')
        bad = 'public class Main { syntax error }'
        good = 'public class Main {public static void main(String[] args){System.out.println(42);}}'
        prompt = '用 Java 编写并运行一个程序'
        fake = FakeDashScope(call('a', {'code': bad, 'timeout_seconds': HOST_SAMPLE_SECONDS}, 'run_host_code'),
                             call('b', {'language': 'java', 'code': good, 'timeout_seconds': HOST_SAMPLE_SECONDS},
                                  'run_host_code'), answer('42'))
        tools = _select_tools(ToolRegistry([self.host, self.sandbox]), None, [], prompt=prompt)
        turn = Turn(fake.model(), prompt, tools=tools)
        def approve(event):
            if event.type == 'approval.required':
                self.assertEqual(event.choices, ['once'])
                self.assertIn('javac.exe', event.arguments_summary)
                self.assertIn(event.arguments_summary.split('\n\n', 1)[1], (bad, good))
                turn.decide(event.approval_id, True, 'once')
        events = await collect(turn, approve)
        self.assertEqual(len(of(events, 'approval.required')), 2)
        failed, corrected = of(events, 'step.end')
        self.assertEqual(failed.status, 'failed')
        self.assertIn('Main.java', failed.output['stderr'])
        self.assertEqual(corrected.output['stdout'].strip(), '42')
        self.assertEqual(corrected.output['language'], 'java')

    def test_validate_executable_inputs(self):
        for fields in ({'code': ' '}, {'code': 'pass\u202e'}, {'code': '1\x00'}, {'code': 'x' * 12001},
                       {'language': 'cmd'}, {'timeout_seconds': 301}, {'timeout_seconds': 0},
                       {'cwd': 'C:\\'}, {'cwd': '..'}, {'cwd': r'Z:\a\..\b'}, {'cwd': r'\\example\share'},
                       {'cwd': 'C:\\aa\nfolder'}, {'executable': 'cmd.exe'}):
            with self.subTest(fields=list(fields)), self.assertRaises(ValidationError):
                HostCode.model_validate({'code': 'pass', **fields})
        with self.assertRaises(ValidationError):
            PythonCode(code='pass', language='powershell')

    async def test_python_stdout_expression_and_new_session(self):
        output = await self.isolated("import statistics\nx = [1, 3, 5]\nprint('中文', statistics.mean(x))\n123**21")
        self.assertEqual(output['status'], 'ok')
        self.assertEqual(output['stdout'].strip(), '中文 3')
        self.assertEqual(output['result'], str(123**21))
        self.assertIn('NameError', (await self.isolated('print(x)'))['stderr'])

    async def test_no_files_environment_network_imports_or_cli_flags(self):
        marker = self.root / 'private.txt'
        marker.write_text('synthetic-private-value')
        with patch.dict(os.environ, {'CASTORICE_FAKE_SECRET': 'synthetic-private-value'}):
            for source in (f'print(open({str(marker)!r}).read())',
                           f'from pathlib import Path\nprint(Path({str(marker)!r}).read_text())',
                           f'open({str(marker)!r},"w").write("changed")',
                           'import socket', 'import subprocess', 'import numpy',
                           f'--mount={self.root}::/data::rw'):
                result = await self.isolated(source)
                self.assertEqual(result['status'], 'error', source)
                self.assertNotIn('synthetic-private-value', str(result))
            self.assertNotIn('synthetic-private-value',
                             str(await self.isolated("import os; print(os.getenv('CASTORICE_FAKE_SECRET'))")))
        self.assertEqual(marker.read_text(), 'synthetic-private-value')

    async def test_output_limit_and_missing_runtime_fail_closed(self):
        output = await self.isolated("print('a'*50000)")
        self.assertEqual(output['status'], 'output_limit')
        self.assertLessEqual(len(output['stdout']), MAX_STREAM)
        with patch('agent.local_code._monty', return_value=self.root / 'missing'), patch('agent.local_code.execute') as run:
            with self.assertRaises(ToolError):
                await self.isolated('123')
            run.assert_not_called()

    async def test_error_then_fix_through_engine(self):
        fake = FakeDashScope(call('bad', {'code': '1/0'}, 'run_python'),
                             call('ok', {'code': 'print(6*7)'}, 'run_python'), answer('42'))
        events = await collect(Turn(fake.model(), 'Calculate', tools=[self.sandbox]))
        steps = of(events, 'step.end')
        self.assertEqual([step.status for step in steps], ['failed', 'completed'])
        self.assertIn('ZeroDivisionError', steps[0].output['stderr'])
        self.assertIn('ZeroDivisionError', str(fake.requests[1]))
        self.assertEqual(steps[1].output['stdout'].strip(), '42')
        self.assertFalse(of(events, 'approval.required'))

    async def test_full_review_refusal_blocks_retries(self):
        source = '# comment\n' * 900 + 'print(42)'
        fake = FakeDashScope(call('a', {'code': source}, 'run_host_code'),
                             call('b', {'code': 'print(1)'}, 'run_host_code'), answer('Declined'))
        turn = Turn(fake.model(), 'Run', tools=[self.host], approved_tools={'run_host_code'})

        def decline(event):
            if event.type == 'approval.required':
                self.assertTrue(event.arguments_summary.endswith(source))
                self.assertIn(str(self.work), event.arguments_summary)
                self.assertEqual(event.choices, ['once'])
                for scope in ('always', 'session'):
                    with self.assertRaises(ValueError):
                        turn.decide(event.approval_id, True, scope)
                turn.decide(event.approval_id, False)

        with patch('agent.local_code.execute') as execute:
            events = await collect(turn, decline)
            execute.assert_not_called()
        self.assertFalse(self.work.exists())
        self.assertEqual(len(of(events, 'approval.required')), 1)
        self.assertEqual([e.status for e in of(events, 'step.end')], ['declined', 'declined'])

    async def test_repeated_code_failures_keep_diagnostics_and_stop(self):
        fake = FakeDashScope(call('first', {'code': '1 / 0'}, 'run_python'),
                             call('second', {'code': '2 / 0'}, 'run_python'))
        events = await collect(Turn(fake.model(), 'Retry', tools=[self.sandbox]))
        self.assertEqual(len(fake.requests), 2)
        self.assertEqual(of(events, 'error')[0].code, 'tool_failed')
        for step in of(events, 'step.end'):
            self.assertEqual(step.status, 'failed')
            self.assertIn('ZeroDivisionError', step.output['stderr'])

    @unittest.skipUnless(os.name == 'nt', 'Windows host runner')
    async def test_approved_python_and_powershell_exchange_only_a_test_file(self):
        py = "import os\nassert not os.getenv('CASTORICE_FAKE_SECRET')\nprint('中文')\nopen('test.txt','w').write('42')"
        ps = "Write-Output ('结果 ' + (Get-Content -LiteralPath 'test.txt'))"
        fake = FakeDashScope(call('a', {'code': py}, 'run_host_code'),
                             call('b', {'language': 'powershell', 'code': ps,
                                        'timeout_seconds': HOST_SAMPLE_SECONDS}, 'run_host_code'), answer('42'))
        turn = Turn(fake.model(), 'Run', tools=[self.host])

        def decide(event):
            if event.type == 'approval.required':
                source = event.arguments_summary.split('\n\n', 1)[1]
                self.assertIn(source, [py, ps])
                if source == py:
                    self.assertFalse(self.work.exists())
                turn.decide(event.approval_id, True, 'once')

        with patch.dict(os.environ, {'CASTORICE_FAKE_SECRET': 'test'}):
            events = await collect(turn, decide)
        self.assertEqual(len(of(events, 'approval.required')), 2)
        steps = of(events, 'step.end')
        self.assertEqual([s.status for s in steps], ['completed', 'completed'], steps)
        self.assertEqual([s.output['stdout'].strip() for s in steps], ['中文', '结果 42'])

    @unittest.skipUnless(os.name == 'nt', 'Windows host runner')
    async def test_timeout_failure_and_cancellation(self):
        async def host(source, **args):
            return await self.host.handler(self.ctx, HostCode(code=source, **args))

        output = await host('import time; time.sleep(20)', timeout_seconds=1)
        self.assertEqual(output['status'], 'timeout')
        output = await host("throw 'test error'", language='powershell', timeout_seconds=HOST_SAMPLE_SECONDS)
        self.assertEqual(output['status'], 'error')
        self.assertIn('test error', output['stderr'])
        task = asyncio.create_task(host("import time; open('start','w').close(); time.sleep(20)"))
        async with asyncio.timeout(8):
            while not (self.work / 'start').is_file():
                await asyncio.sleep(.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
