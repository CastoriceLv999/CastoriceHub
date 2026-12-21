"""Offline tests for the read-only file tools (agent/files.py) and how the agent API offers them.

Each test builds a granted folder with a folder next to it that is not granted, in a temporary
folder beside this file: Windows keeps its own temporary folder under AppData, which the file tools
refuse outside a granted folder. The model is the fake DashScope server, so no network or API quota
is used. The tests for network paths, device names and junctions run on Windows only.

FileApprovalServerTests answers the approval card through the HTTP API on a real server while the
turn waits, as the Agent page does, with the settings saved in the temporary folder.
"""
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent.api import agent_router
from agent.engine import Turn
from agent.events import EVENT_ADAPTER
from agent import files
from agent.files import APPROVED, MAX_CHARS, ReadFile, file_tools
from agent.tools import ToolDeclined, ToolError, ToolRegistry
from configuration import Configuration
from providers.dashscope_responses import DEFAULT_BASE_URL
from test_agent_engine import answer, call, collect, of, outputs
from test_dashscope_responses import FakeDashScope
from test_hero_scenario import LiveServer

WINDOWS = os.name == 'nt'
HERE = Path(__file__).resolve().parent


def ask_file(path, folder=None):
    """The approval card for a file; with `folder`, the card also offers to grant that folder."""
    always = f'\n选择“始终允许”会把所在的文件夹 {folder} 加入无需询问即可读取的文件夹。' if folder else ''
    return f'读取未授权位置的文件（只读）：\n{path}{always}'


def ask_folder(path, always=False):
    return f'查看未授权的文件夹，并读取其中的文件（只读）：\n{path}' + (
        '\n选择“始终允许”会把此文件夹加入无需询问即可读取的文件夹。' if always else '')


class Context:
    """The part of ToolContext the file tools use. `approve()` records each question in `asked` and
    what the card offered in `offered`, and takes the user's answers from `answers` in order: 'always',
    'session' (or True) and False for "deny". With no answer left, the user says no. As in
    Turn.decide(), "always" runs the tool's hook and counts for this session if saving fails."""

    def __init__(self, lang, turn_state, session_state, answers, asked, offered):
        self.lang, self.call_id, self.message_id, self.attachments = lang, 'call_1', 'msg_1', []
        self.turn_state, self.session_state = turn_state, session_state
        self.answers, self.asked, self.offered = answers, asked, offered
        self.cited = []

    async def progress(self, progress=None, detail=''):
        pass

    def charge(self, amount):
        pass

    def cite(self, source):
        self.cited.append(source)
        return f'c{len(self.cited)}'

    async def approve(self, summary, *, choices=(), always=None):
        self.asked.append(summary)
        self.offered.append(tuple(choices))
        decision = self.answers.pop(0) if self.answers else False
        if not decision:
            raise ToolDeclined(summary)
        decision = 'session' if decision is True else decision
        if decision not in choices:
            raise AssertionError(f'The card did not offer {decision!r}: {choices}')
        if decision == 'always' and always is not None and always() is False:
            return 'session'
        return decision


class FileToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=HERE)
        self.addCleanup(directory.cleanup)
        self.base = Path(os.path.realpath(directory.name))
        self.granted = self.base / '资料'
        self.outside = self.base / 'private'
        for folder in (self.granted / 'sub' / 'deeper', self.granted / 'node_modules' / 'pkg', self.granted / '.ssh',
                       self.outside, self.base / '资料-copy'):
            folder.mkdir(parents=True)
        (self.granted / 'notes.txt').write_bytes('第一行\r\n第二行\r\n'.encode('utf-8'))
        (self.granted / 'old.txt').write_bytes('旧文件，GB18030 编码'.encode('gb18030'))
        (self.granted / 'wide.txt').write_bytes('UTF-16 文本'.encode('utf-16'))
        (self.granted / 'image.bin').write_bytes(b'\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR')
        (self.granted / 'sub' / 'report.md').write_text('# Report\nRevenue grew 12%.\n', encoding='utf-8')
        (self.granted / 'sub' / 'deeper' / 'data.csv').write_text('year,value\n2026,12\n', encoding='utf-8')
        (self.granted / 'node_modules' / 'pkg' / 'index.js').write_text('module.exports = 1', encoding='utf-8')
        (self.granted / '.env').write_text('API_KEY=secret', encoding='utf-8')
        (self.granted / '.ssh' / 'config').write_text('Host example', encoding='utf-8')
        (self.granted / 'server.key').write_text('-----BEGIN PRIVATE KEY-----', encoding='utf-8')
        (self.outside / 'secret.txt').write_text('outside the grant', encoding='utf-8')
        (self.base / '资料-copy' / 'copy.txt').write_text('a sibling whose name starts like the grant', encoding='utf-8')
        self.settings = self.granted / 'settings.json'  # Stands for the app's own settings file.
        self.settings.write_text('{"secret": "x"}', encoding='utf-8')
        self.folders = [str(self.granted)]
        self.extracted, self.grants = [], []
        self.state, self.session = {}, {}  # One turn's state, and the conversation's.
        self.answers, self.asked, self.offered = [], [], []  # The user's answers, the questions and what they offered.
        self.known = []  # The user's common folders that the note names; none unless a test sets them.
        self.tools = self.make_tools()

    def extract(self, path, extension):
        self.extracted.append((path.name, extension))
        return {'.pdf': 'PDF text: revenue grew 12%.'}.get(extension, '')

    def make_tools(self, **options):
        options.setdefault('known', lambda: self.known)
        return {tool.name: tool for tool in file_tools(lambda: self.folders, self.extract, protected=[self.settings], **options)}

    def allow_always(self, saved=True, **options):
        """Gives the tools a way to grant folders, as main.py does with the settings. Each folder is
        recorded in `grants`, and added to the granted folders unless `saved` is False."""

        def grant(folder):
            self.grants.append(folder)
            if saved:
                self.folders = [*self.folders, folder]
            return saved

        self.tools = self.make_tools(grant=grant, **options)

    async def run_tool(self, name, lang='zh-CN', **arguments):
        tool = self.tools[name]
        context = Context(lang, self.state, self.session, self.answers, self.asked, self.offered)
        return await tool.handler(context, tool.parameters.model_validate(arguments))

    async def refused(self, name, **arguments):
        with self.assertRaises(ToolError) as caught:
            await self.run_tool(name, **arguments)
        return str(caught.exception)

    async def declined(self, name, **arguments):
        with self.assertRaises(ToolDeclined):
            await self.run_tool(name, **arguments)

    # ------------------------------------------------------------ listing
    async def test_lists_the_granted_folder_without_secrets(self):
        result = await self.run_tool('list_folder')
        self.assertEqual(result['folder'], str(self.granted))
        self.assertEqual([Path(entry['path']).name for entry in result['entries']],
                         ['node_modules', 'sub', 'image.bin', 'notes.txt', 'old.txt', 'wide.txt'])
        notes = result['entries'][3]
        self.assertEqual((notes['path'], notes['type'], notes['size']), (str(self.granted / 'notes.txt'), 'file', 22))
        self.assertRegex(notes['modified'], r'^\d{4}-\d\d-\d\d \d\d:\d\d$')
        self.assertEqual(result['entries'][0]['type'], 'folder')
        self.assertNotIn('size', result['entries'][0])
        self.assertFalse(result['truncated'])
        self.assertEqual(self.asked, [])  # A granted folder opens without asking.

    async def test_recursive_listing_with_a_pattern_and_a_limit(self):
        found = await self.run_tool('list_folder', recursive=True, pattern='*.MD')
        self.assertEqual([entry['path'] for entry in found['entries']], [str(self.granted / 'sub' / 'report.md')])
        everything = [entry['path'] for entry in (await self.run_tool('list_folder', recursive=True))['entries']]
        self.assertIn(str(self.granted / 'sub' / 'deeper' / 'data.csv'), everything)
        self.assertIn(str(self.granted / 'node_modules'), everything)
        self.assertNotIn(str(self.granted / 'node_modules' / 'pkg'), everything)  # Listed, but not looked into.
        self.assertFalse(any('.ssh' in path or '.env' in path for path in everything))
        contains = await self.run_tool('list_folder', pattern='NOTES')  # Without a wildcard: names that contain it.
        self.assertEqual([Path(entry['path']).name for entry in contains['entries']], ['notes.txt'])
        limited = await self.run_tool('list_folder', limit=2)
        self.assertEqual((limited['count'], limited['truncated']), (2, True))
        self.assertIn('pattern', limited['hint'])
        none = await self.run_tool('list_folder', pattern='*.pptx')
        self.assertEqual((none['entries'], none['hint']), ([], 'No names match the pattern.'))

    async def test_several_granted_folders(self):
        second = self.base / 'second'
        second.mkdir()
        (second / 'b.txt').write_text('B', encoding='utf-8')
        self.folders = [str(self.granted), str(second), str(second) + os.sep]
        roots = await self.run_tool('list_folder')
        self.assertEqual([entry['path'] for entry in roots['entries']], [str(self.granted), str(second)])
        self.assertIsNone(roots['folder'])
        # A relative path is tried in each granted folder.
        self.assertEqual((await self.run_tool('read_file', path='b.txt'))['path'], str(second / 'b.txt'))
        self.assertEqual(self.asked, [])
        # Among many granted folders, the pattern matches any part of the path, not only the last name.
        (self.granted / 'docs').mkdir()
        (second / 'docs').mkdir()
        self.folders = [str(self.granted / 'docs'), str(second / 'docs')]
        found = await self.run_tool('list_folder', pattern='资料')
        self.assertEqual(([entry['path'] for entry in found['entries']], found['truncated']), ([str(self.granted / 'docs')], False))
        limited = await self.run_tool('list_folder', limit=1)
        self.assertEqual((limited['count'], limited['truncated']), (1, True))
        self.assertIn('narrow down with pattern', limited['hint'])
        self.assertEqual((await self.run_tool('list_folder', pattern='nothing'))['hint'], 'No granted folder matches the pattern.')

    async def test_granted_folders_are_resolved_once_per_turn(self):
        second = self.base / 'second'
        second.mkdir()
        with mock.patch('agent.files.granted_roots', wraps=files.granted_roots) as resolve:
            await self.run_tool('list_folder')
            await self.run_tool('read_file', path='notes.txt')
            self.assertEqual(resolve.call_count, 1)
            self.folders = [str(self.granted), str(second)]  # The settings changed: resolved again.
            await self.run_tool('list_folder')
            await self.run_tool('read_file', path='notes.txt')
            self.assertEqual(resolve.call_count, 2)
            self.state.clear()  # The next turn.
            await self.run_tool('read_file', path='notes.txt')
            self.assertEqual(resolve.call_count, 3)

    # ------------------------------------------------------------ reading
    async def test_reads_text_in_common_encodings(self):
        notes = await self.run_tool('read_file', path=str(self.granted / 'notes.txt'))
        self.assertEqual((notes['text'], notes['characters'], notes['next_start']), ('第一行\n第二行\n', 8, None))
        self.assertEqual(notes['cite'], 'c1')  # The file is a source the answer can cite.
        self.assertEqual((await self.run_tool('read_file', path=str(self.granted / 'old.txt')))['text'], '旧文件，GB18030 编码')
        self.assertEqual((await self.run_tool('read_file', path=str(self.granted / 'wide.txt')))['text'], 'UTF-16 文本')
        relative = await self.run_tool('read_file', path='sub/report.md')
        self.assertEqual((relative['path'], relative['name']), (str(self.granted / 'sub' / 'report.md'), 'report.md'))
        quoted = await self.run_tool('read_file', path=f'  "{self.granted / "notes.txt"}" ')
        self.assertEqual(quoted['characters'], 8)

    async def test_long_text_comes_in_pages_that_end_at_line_breaks(self):
        body = ''.join(f'第 {index} 行：' + '内容' * 20 + '\n' for index in range(400))
        path = str(self.granted / 'long.txt')
        (self.granted / 'long.txt').write_text(body, encoding='utf-8')
        first = await self.run_tool('read_file', path=path, max_chars=1000)
        self.assertLessEqual(len(first['text']), 1000)
        self.assertTrue(first['text'].endswith('\n'))
        self.assertEqual((first['start'], first['next_start'], first['characters']), (0, first['end'], len(body)))
        self.assertIn(f"start={first['end']}", first['more'])
        pages, start = [], 0
        while start is not None:
            page = await self.run_tool('read_file', path=path, start=start, max_chars=5000)
            pages.append(page['text'])
            start = page['next_start']
        self.assertEqual(''.join(pages), body)
        self.assertNotIn('more', page)
        self.assertIn(f'只有 {len(body)} 个字符', await self.refused('read_file', path=path, start=len(body) + 5))
        # Numbers out of range are moved into range rather than rejected.
        clamped = ReadFile.model_validate({'path': path, 'start': -3, 'max_chars': 999999})
        self.assertEqual((clamped.start, clamped.max_chars), (0, MAX_CHARS))

    async def test_documents_go_through_the_extractor_once(self):
        (self.granted / 'report.pdf').write_bytes(b'%PDF-1.4 not a real PDF')
        first = await self.run_tool('read_file', path=str(self.granted / 'report.pdf'))
        second = await self.run_tool('read_file', path=str(self.granted / 'report.pdf'))
        self.assertEqual((first['text'], second['text']), ('PDF text: revenue grew 12%.',) * 2)
        self.assertEqual(self.extracted, [('report.pdf', '.pdf')])
        (self.granted / 'scan.docx').write_bytes(b'PK not a real document')
        self.assertIn('scan.docx 中没有可读取的文字', await self.refused('read_file', path=str(self.granted / 'scan.docx')))

    async def test_binary_missing_and_wrong_kind_of_path(self):
        self.assertIn('无法以文字读取 image.bin', await self.refused('read_file', path=str(self.granted / 'image.bin')))
        missing = await self.refused('read_file', path=str(self.granted / 'note.txt'))
        self.assertIn(f'找不到 {self.granted / "note.txt"}', missing)
        self.assertIn(str(self.granted / 'notes.txt'), missing)  # A similar name, so the next try can be right.
        self.assertNotIn('.env', missing)
        self.assertIn('是文件夹，不是文件', await self.refused('read_file', path=str(self.granted / 'sub')))
        self.assertIn('不是文件夹', await self.refused('list_folder', path=str(self.granted / 'notes.txt')))
        self.assertIn('was not found', await self.refused('list_folder', lang='en-US', path=str(self.granted / 'gone')))

    # ------------------------------------------------------------ other locations
    async def test_other_locations_ask_first_and_stay_allowed_for_the_session(self):
        secret = self.outside / 'secret.txt'
        self.answers.append('session')
        # Written with .. from the granted folder: asked for, and shown, as where it really is.
        result = await self.run_tool('read_file', path=str(self.granted / '..' / 'private' / 'secret.txt'))
        self.assertEqual((result['text'], result['path']), ('outside the grant', str(secret)))
        self.assertEqual((self.asked, self.offered), ([ask_file(secret)], [('session',)]))  # Nowhere to save "always".
        await self.run_tool('read_file', path='../private/secret.txt')  # Allowed for the rest of the conversation.
        self.assertEqual(len(self.asked), 1)
        # Allowing a file does not open its folder. A location the user declined is not asked for again in this turn.
        await self.declined('list_folder', lang='en-US', path=str(self.outside))
        self.assertEqual(self.asked[1], f'Open a folder that is not granted, and read the files in it (read-only):\n{self.outside}')
        await self.declined('list_folder', path=str(self.outside), recursive=True)
        self.assertEqual(len(self.asked), 2)
        # A sibling whose name starts like the granted folder is another location.
        await self.declined('read_file', path=str(self.base / '资料-copy' / 'copy.txt'))
        self.assertEqual(self.asked[2], ask_file(self.base / '资料-copy' / 'copy.txt'))
        # The next turn of the conversation still reads the file, and asks again for the folder.
        self.state.clear()
        self.assertEqual((await self.run_tool('read_file', path=str(secret)))['text'], 'outside the grant')
        await self.declined('list_folder', path=str(self.outside))
        self.assertEqual(len(self.asked), 4)
        # A new conversation asks again.
        self.state.clear()
        self.session.clear()
        await self.declined('read_file', path=str(secret))
        self.assertEqual(len(self.asked), 5)

    async def test_an_allowed_folder_opens_its_files_and_subfolders(self):
        (self.outside / 'inner').mkdir()
        (self.outside / 'inner' / 'deep.txt').write_text('deep', encoding='utf-8')
        (self.outside / '.env').write_text('TOKEN=x', encoding='utf-8')
        self.answers.append(True)
        listed = await self.run_tool('list_folder', path=str(self.outside), recursive=True)
        self.assertEqual([entry['path'] for entry in listed['entries']],
                         [str(self.outside / 'inner'), str(self.outside / 'secret.txt'), str(self.outside / 'inner' / 'deep.txt')])
        self.assertEqual(self.asked, [ask_folder(self.outside)])
        self.assertEqual((await self.run_tool('read_file', path=str(self.outside / 'inner' / 'deep.txt')))['text'], 'deep')
        self.assertIn('可能含有密钥或密码', await self.refused('read_file', path=str(self.outside / '.env')))
        # Now that the folder may be looked at, a mistyped name gets suggestions from it.
        self.assertIn(str(self.outside / 'secret.txt'), await self.refused('read_file', path=str(self.outside / 'secret.tx')))
        self.assertEqual(len(self.asked), 1)

    async def test_always_allow_adds_the_folder_to_the_settings(self):
        (self.outside / 'inner').mkdir()
        (self.outside / 'inner' / 'deep.txt').write_text('deep', encoding='utf-8')
        self.allow_always()
        self.answers.append('always')
        listed = await self.run_tool('list_folder', path=str(self.outside), recursive=True)
        self.assertEqual((self.asked, self.offered), ([ask_folder(self.outside, always=True)], [('always', 'session')]))
        self.assertEqual(self.folders, [str(self.granted), str(self.outside)])
        self.assertIn(str(self.outside / 'inner' / 'deep.txt'), [entry['path'] for entry in listed['entries']])
        self.assertEqual(self.session[APPROVED], [])  # Saved in the settings rather than for the session.
        # Another conversation opens it without asking, and the model is told about it.
        self.state.clear()
        self.session.clear()
        self.assertEqual((await self.run_tool('read_file', path=str(self.outside / 'inner' / 'deep.txt')))['text'], 'deep')
        self.assertEqual(len(self.asked), 1)
        self.assertIn(f'- {self.outside}', self.tools['read_file'].instructions('zh-CN'))

    async def test_always_allow_for_a_file_grants_the_folder_that_holds_it(self):
        secret = self.outside / 'secret.txt'
        self.allow_always()
        self.answers.append('always')
        await self.run_tool('read_file', lang='en-US', path=str(secret))
        self.assertEqual(self.asked, [f'Read a file outside the granted folders (read-only):\n{secret}\n"Always allow" adds '
                                      f'the folder that holds it, {self.outside}, to the folders read without asking.'])
        self.assertEqual(self.grants, [str(self.outside)])
        listed = await self.run_tool('list_folder', path=str(self.outside))
        self.assertEqual([entry['path'] for entry in listed['entries']], [str(secret)])
        self.assertEqual(len(self.asked), 1)

    async def test_external_session_never_offers_a_permanent_grant(self):
        self.allow_always()
        self.session['session_grants_only'] = True
        secret = self.outside / 'secret.txt'
        self.answers.append('session')
        await self.run_tool('read_file', path=str(secret))
        self.assertEqual((self.asked, self.offered, self.grants), ([ask_file(secret)], [('session',)], []))

    async def test_always_allow_is_offered_only_when_it_can_be_saved(self):
        secret = self.outside / 'secret.txt'
        self.allow_always(max_folders=1)  # The settings hold as many folders as they can.
        self.answers.append('session')
        await self.run_tool('read_file', path=str(secret))
        self.assertEqual((self.asked, self.offered, self.grants), ([ask_file(secret)], [('session',)], []))
        # Saving fails: "always" counts for this session, and the settings stay as they were.
        self.session.clear()
        self.allow_always(saved=False)
        self.answers.append('always')
        self.assertEqual((await self.run_tool('read_file', path=str(secret)))['text'], 'outside the grant')
        self.assertEqual((self.offered[1], self.grants, self.folders), (('always', 'session'), [str(self.outside)], [str(self.granted)]))
        await self.run_tool('read_file', path=str(secret))
        self.assertEqual(len(self.asked), 2)

    async def test_some_locations_are_refused_without_asking(self):
        missing = await self.refused('read_file', path=str(self.outside / 'secret.tx'))
        self.assertIn('找不到', missing)
        self.assertNotIn('secret.txt', missing)  # No names from a folder the user has not allowed.
        self.assertIn('不能查看整个磁盘', await self.refused('list_folder', path=self.base.anchor))
        for path in (self.outside / '.env', self.outside / '.git' / 'config', self.outside / 'id_ed25519',
                     self.base / 'AppData' / 'Roaming' / 'notes.txt'):
            self.assertIn('可能含有密钥或密码', await self.refused('read_file', path=str(path)), path)
        self.assertIn('可能含有密钥或密码', await self.refused('list_folder', path=str(self.outside / '.ssh')))
        self.assertEqual(self.asked, [])

    async def test_the_home_folder_can_be_written_as_a_tilde(self):
        self.answers.append(True)
        with mock.patch.dict(os.environ, {'USERPROFILE': str(self.base), 'HOME': str(self.base)}):
            result = await self.run_tool('read_file', path='~/private/secret.txt')
        self.assertEqual(result['path'], str(self.outside / 'secret.txt'))
        self.assertEqual(self.asked, [ask_file(self.outside / 'secret.txt')])

    async def test_refuses_secrets_and_the_settings_file(self):
        for path in (self.granted / '.env', self.granted / '.env.', self.granted / '.ssh' / 'config',
                     self.granted / 'server.key', self.settings):
            self.assertIn('可能含有密钥或密码', await self.refused('read_file', path=str(path)), path)
        self.assertIn('可能含有密钥或密码', await self.refused('list_folder', path=str(self.granted / '.ssh')))
        self.assertEqual(self.asked, [])
        # Granting such a folder directly means the user wants it read.
        self.folders = [str(self.granted / '.ssh')]
        self.assertEqual((await self.run_tool('read_file', path=str(self.granted / '.ssh' / 'config')))['text'], 'Host example')

    async def test_without_a_usable_folder(self):
        self.folders = []
        self.assertIn('还没有授权任何文件夹', await self.refused('list_folder'))
        self.folders = [str(self.base / 'deleted'), str(Path(self.base.anchor)), 'relative']
        self.assertIn('无法使用路径', await self.refused('read_file', path='notes.txt'))  # Relative to nothing.
        self.answers.append(True)
        self.assertEqual((await self.run_tool('read_file', path=str(self.granted / 'notes.txt')))['characters'], 8)
        self.assertEqual(self.asked, [ask_file(self.granted / 'notes.txt')])

    @unittest.skipUnless(WINDOWS, 'Windows paths')
    async def test_refuses_network_device_and_stream_paths(self):
        notes = str(self.granted / 'notes.txt')
        for path in ('\\\\server\\share\\a.txt', '//server/share/a.txt', '\\\\?\\' + notes, '\\\\.\\PhysicalDrive0'):
            self.assertIn('不能读取网络路径或设备路径', await self.refused('read_file', path=path), path)
        for path in (notes + ':hidden', notes + '::$DATA', str(self.granted / 'CON'), str(self.granted / 'nul.txt'),
                     str(self.granted / 'sub' / 'COM1 .log'), 'C:notes.txt', '\\notes.txt', 'line\nbreak.txt'):
            self.assertIn('无法使用路径', await self.refused('read_file', path=path), path)
        self.assertEqual(self.asked, [])

    @unittest.skipUnless(WINDOWS, 'directory junctions')
    async def test_junctions_are_judged_by_where_they_lead(self):
        import _winapi
        _winapi.CreateJunction(str(self.outside), str(self.granted / 'shortcut'))
        _winapi.CreateJunction(str(self.granted / 'sub'), str(self.granted / 'inside'))
        _winapi.CreateJunction(str(self.granted / '.ssh'), str(self.granted / 'harmless'))
        # Out of the granted folder: asked for by the place it leads to.
        await self.declined('read_file', path=str(self.granted / 'shortcut' / 'secret.txt'))
        self.assertEqual(self.asked, [ask_file(self.outside / 'secret.txt')])
        listed = [entry['path'] for entry in (await self.run_tool('list_folder', recursive=True))['entries']]
        self.assertIn(str(self.granted / 'shortcut'), listed)  # Shown, but not followed.
        self.assertNotIn(str(self.granted / 'shortcut' / 'secret.txt'), listed)
        self.assertNotIn(str(self.granted / 'harmless' / 'config'), listed)
        self.assertIn(str(self.granted / 'inside' / 'report.md'), listed)
        inside = await self.run_tool('read_file', path=str(self.granted / 'inside' / 'report.md'))
        self.assertEqual(inside['path'], str(self.granted / 'inside' / 'report.md'))
        self.assertIn('可能含有密钥或密码', await self.refused('read_file', path=str(self.granted / 'harmless' / 'config')))
        self.assertEqual(len(self.asked), 1)

    # ------------------------------------------------------------ in a turn
    def test_the_note_names_the_first_granted_folders_only(self):
        extra = [self.base / f'extra {index}' for index in range(3)]
        for folder in extra:
            folder.mkdir()
        self.folders = [str(self.base / 'deleted'), str(self.granted), str(self.granted) + os.sep, *map(str, extra), 'relative']
        with mock.patch('agent.files.MAX_NOTED', 2):
            note = self.tools['read_file'].instructions('zh-CN')
            english = self.tools['read_file'].instructions('en-US')
        self.assertIn(f'- {self.granted}\n- {extra[0]}\n另有 2 个已授权的文件夹未列出：不带 path 调用 list_folder 可列出全部', note)
        self.assertNotIn(str(extra[1]), note)
        self.assertNotIn('deleted', note)  # Missing folders are not named.
        self.assertIn(f'- {extra[0]}\nGranted folders not listed here: 2. Call list_folder without a path', english)
        with mock.patch('agent.files.MAX_NOTED', 4):  # All fit: no count.
            self.assertNotIn('另有', self.tools['read_file'].instructions('zh-CN'))

    def test_the_note_names_the_common_folders_and_that_calling_a_tool_asks(self):
        # A small model read "the user is asked first" as "ask in the reply" and called no tool, so no card appeared.
        desktop = self.base / 'Desktop'
        desktop.mkdir()
        self.known = [('desktop', desktop), ('downloads', self.outside)]
        note, english = self.tools['read_file'].instructions('zh-CN'), self.tools['read_file'].instructions('en-US')
        self.assertIn(f'- {self.granted}\n用户的常用文件夹：\n- 桌面：{desktop}\n- 下载：{self.outside}\n先用 list_folder', note)
        self.assertIn('应用会弹出确认框请用户选择，所以不用先在回答中征求许可。用户请你查看某个位置，或问你能否查看时，直接调用工具。', note)
        self.assertIn(f"The user's common folders:\n- Desktop: {desktop}\n- Downloads: {self.outside}\n", english)
        self.assertIn('the app asks the user on an approval card, so do not ask for permission in your reply first', english)
        self.folders = []  # Nothing granted: the same folders and the same rule.
        note = self.tools['list_folder'].instructions('zh-CN')
        self.assertTrue(note.startswith(f'用户还没有授权文件夹。\n用户的常用文件夹：\n- 桌面：{desktop}\n'), note)
        self.assertIn('直接调用工具', note)
        self.known = []
        self.assertTrue(self.tools['list_folder'].instructions('zh-CN').startswith('用户还没有授权文件夹。\nlist_folder'))
        for tool in self.tools.values():
            self.assertIn('calling this tool makes the app ask the user on an approval card', tool.description)

    def test_the_common_folders_are_where_windows_keeps_them(self):
        found = files.known_folders()
        self.assertLessEqual({key for key, _ in found}, {'desktop', 'documents', 'downloads'})
        self.assertTrue(all(path.is_dir() for _, path in found))
        if os.name == 'nt':
            import ctypes
            buffer = ctypes.create_unicode_buffer(260)  # SHGetFolderPathW, the older API, as a second opinion.
            if ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buffer) == 0 and os.path.isdir(buffer.value):
                self.assertEqual(dict(found).get('desktop'), Path(buffer.value))
            self.assertIsNone(files._known_folder('00000000-0000-0000-0000-000000000001'))  # Unknown id

    def test_offered_by_default_with_a_note_on_the_folders(self):
        registry = ToolRegistry(self.tools.values())
        self.assertEqual([tool.name for tool in registry.select(None)], ['list_folder', 'read_file'])
        self.assertTrue(all(tool.risk == 'local' and tool.approval == 'auto' for tool in self.tools.values()))
        notes = {tool.instructions('en-US') for tool in self.tools.values()}
        self.assertEqual(len(notes), 1)  # The same note, so a turn adds it once.
        self.assertIn(f'- {self.granted}', notes.pop())
        self.folders = []
        self.assertIn('has not granted any folders', self.tools['read_file'].instructions('en-US'))

    async def test_a_turn_lists_and_reads_a_file(self):
        notes = str(self.granted / 'notes.txt')
        fake = FakeDashScope(call('call_1', {}, name='list_folder'), call('call_2', {'path': notes}, name='read_file'),
                             call('call_3', {'path': notes, 'start': 0}, name='read_file'), answer('The notes have two lines.'))
        tools = ToolRegistry(self.tools.values()).select(None)
        events = await collect(Turn(fake.model(), 'What is in my notes?', tools=tools))

        self.assertEqual([event.label for event in of(events, 'step.start')], ['正在查看文件夹', '正在读取文件', '正在读取文件'])
        self.assertEqual([event.summary for event in of(events, 'step.end')],
                         ['列出 6 项', '已读取 notes.txt（8 字）', '已读取 notes.txt（8 字）'])
        citations = of(events, 'citation')  # Two reads of one file are one source.
        self.assertEqual([(item.id, item.source_type, item.title, item.quote) for item in citations],
                         [('c1', 'document', 'notes.txt', notes)])
        self.assertEqual([event.citations for event in of(events, 'step.end')], [[], ['c1'], ['c1']])
        read = json.loads(outputs(fake.requests[2])[-1]['output'])
        self.assertEqual((read['text'], read['cite']), ('第一行\n第二行\n', 'c1'))
        self.assertEqual(read['citation'], '回答中用到本结果内容的句子，在句末写上 [c1]。')
        self.assertIn(f'- {self.granted}', fake.requests[0]['body']['instructions'])
        self.assertIn('[c1][c3]', fake.requests[0]['body']['instructions'])
        self.assertEqual(of(events, 'approval.required'), [])
        self.assertEqual(events[-1].status, 'completed')

    async def test_a_turn_asks_before_opening_other_locations(self):
        secret = str(self.outside / 'secret.txt')
        fake = FakeDashScope(call('call_1', {'path': secret}, name='read_file'), call('call_2', {'path': secret}, name='read_file'),
                             call('call_3', {'path': str(self.outside)}, name='list_folder'),
                             call('call_4', {'path': str(self.outside)}, name='list_folder'), answer('Read it.'))
        turn = Turn(fake.model(), 'Read my secret', tools=ToolRegistry(self.tools.values()).select(None))
        answers = [True, False]

        def on_event(event):
            if event.type == 'approval.required':  # The user answers after a moment.
                asyncio.get_running_loop().call_later(0.1, turn.decide, event.approval_id, answers.pop(0))

        events = await asyncio.wait_for(collect(turn, on_event), 10)
        approvals = of(events, 'approval.required')
        self.assertEqual([(item.step_id, item.tool, item.arguments_summary, item.choices) for item in approvals],
                         [('call_1', 'read_file', ask_file(secret), ['session']),
                          ('call_3', 'list_folder', ask_folder(self.outside), ['session'])])
        self.assertEqual([(end.step_id, end.status) for end in of(events, 'step.end')],
                         [('call_1', 'completed'), ('call_2', 'completed'), ('call_3', 'declined'), ('call_4', 'declined')])
        self.assertIn('用户拒绝了此操作。', outputs(fake.requests[3])[-1]['output'])
        self.assertEqual(events[-1].status, 'completed')  # Declined steps are not failures.


class FileApiTests(unittest.TestCase):
    def make_client(self, fake, folders):
        def runtime(module):
            return {'api_key': 'offline-test-key', 'model': 'qwen4-35b-a3b', 'base_url': DEFAULT_BASE_URL}
        app = FastAPI()
        app.include_router(agent_router(runtime, {}, instructions='Be brief.', registry=ToolRegistry(file_tools(lambda: folders)),
                                        model_factory=lambda route: fake.model(route['model'])))
        return TestClient(app)

    def turn(self, client, **body):
        return client.post('/api/v1/agent', json={'messages': [{'role': 'user', 'content': 'Hi'}], **body})

    def test_file_tools_are_offered_without_a_granted_folder(self):
        fake = FakeDashScope(answer('Hi.'))
        client = self.make_client(fake, [])
        self.assertEqual(self.turn(client, tools=['read_file']).status_code, 200)
        self.assertIn('用户还没有授权文件夹', fake.requests[0]['body']['instructions'])
        tools = client.get('/api/v1/agent/protocol').json()['tools']
        self.assertEqual([tool['name'] for tool in tools], ['list_folder', 'read_file'])

    def test_the_instructions_name_the_granted_folders(self):
        with tempfile.TemporaryDirectory() as folder:
            fake = FakeDashScope(answer('Hi.'), answer('Hi again.'))
            client = self.make_client(fake, [folder])
            self.assertEqual(self.turn(client, lang='en-US').status_code, 200)
            first = fake.requests[0]['body']
            self.assertIn('read-only access to these folders, without asking', first['instructions'])
            self.assertIn(f'- {folder}', first['instructions'])
            self.assertEqual(first['instructions'].count('Use list_folder to see what is in them'), 1)
            self.assertEqual([tool['name'] for tool in first['tools']], ['list_folder', 'read_file'])
            self.assertEqual(self.turn(client, tools=[]).status_code, 200)  # No file tools, no folder list.
            self.assertNotIn(folder, fake.requests[1]['body']['instructions'])


class FileApprovalServerTests(unittest.TestCase):
    """The approval card through the HTTP API on a real server, answered while the turn waits, as
    the Agent page does. The settings are real and saved in the temporary folder."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=HERE)
        self.addCleanup(directory.cleanup)
        base = Path(os.path.realpath(directory.name))
        self.granted, self.outside, self.other = base / '资料', base / 'private', base / 'other'
        for folder in (self.granted, self.outside, self.other):
            folder.mkdir()
        self.secret, self.note = self.outside / 'secret.txt', self.other / 'note.txt'
        self.secret.write_text('outside the grant', encoding='utf-8')
        self.note.write_text('another folder', encoding='utf-8')
        self.configuration = Configuration(base / 'data')
        self.assertTrue(self.configuration.grant_folder(str(self.granted)))
        self.fake = FakeDashScope()

    def turn(self, client, *answers, conversation_id=None):
        """Streams one turn. Each approval gets the next of `answers`: the bodies the page posts, in
        order. Returns the events and the (status, body) of each post."""
        events, posted, answers = [], [], list(answers)
        body = {'messages': [{'role': 'user', 'content': 'Read my file'}], 'conversation_id': conversation_id}
        with client.stream('POST', '/api/v1/agent', json=body) as response:
            self.assertEqual(response.status_code, 200)
            for line in response.iter_lines():
                if not line.startswith('data: '):
                    continue
                event = EVENT_ADAPTER.validate_json(line.removeprefix('data: '))
                events.append(event)
                if event.type == 'approval.required':
                    url = f'/api/v1/agent/{events[0].message_id}/approvals/{event.approval_id}'
                    for decision in answers.pop(0):
                        reply = client.post(url, json=decision)
                        posted.append((reply.status_code, reply.json()))
        self.assertEqual(answers, [])
        return events, posted

    def test_each_answer_of_the_card(self):
        configuration = self.configuration
        tools = file_tools(lambda: configuration.value['folders'], protected=(configuration.path,),
                           grant=configuration.grant_folder, max_folders=2)
        runtime = lambda module: {'api_key': 'offline-test-key', 'model': 'qwen4-35b-a3b', 'base_url': DEFAULT_BASE_URL}
        app = FastAPI()
        app.include_router(agent_router(runtime, {}, instructions='Be brief.', registry=ToolRegistry(tools),
                                        model_factory=lambda route: self.fake.model(route['model'])))
        secret, granted, outside = str(self.secret), str(self.granted), str(self.outside)
        session, always, deny = {'approved': True, 'scope': 'session'}, {'approved': True, 'scope': 'always'}, {'approved': False}
        with LiveServer(app) as server, httpx.Client(base_url=server.url, timeout=10, trust_env=False) as client:
            # "Allow for this session"
            self.fake.responses.extend([call('call_1', {'path': secret}, name='read_file'), answer('Read.', 'resp_a1')])
            events, posted = self.turn(client, [session])
            approval, = of(events, 'approval.required')
            self.assertEqual((approval.arguments_summary, approval.choices), (ask_file(secret, outside), ['always', 'session']))
            self.assertEqual(posted, [(200, {'ok': True, 'decision': 'session'})])
            self.assertEqual([end.status for end in of(events, 'step.end')], ['completed'])
            self.assertEqual(configuration.value['folders'], [granted])  # Not saved.
            # The next turn of the conversation reads the file without asking. "Deny" for another folder.
            self.fake.responses.extend([call('call_2', {'path': secret}, name='read_file'),
                                        call('call_3', {'path': str(self.other)}, name='list_folder'), answer('Read again.', 'resp_a2')])
            events, posted = self.turn(client, [deny], conversation_id=events[0].conversation_id)
            self.assertEqual([item.step_id for item in of(events, 'approval.required')], ['call_3'])
            self.assertEqual(posted, [(200, {'ok': True, 'decision': 'declined'})])
            self.assertEqual([end.status for end in of(events, 'step.end')], ['completed', 'declined'])
            # A new conversation asks again. "Always allow" saves the folder in the settings before it answers.
            revision = configuration.value['revision']
            self.fake.responses.extend([call('call_4', {'path': secret}, name='read_file'), answer('Read.', 'resp_b')])
            events, posted = self.turn(client, [always])
            self.assertEqual(posted, [(200, {'ok': True, 'decision': 'always'})])
            self.assertEqual((configuration.value['folders'], configuration.value['revision']), ([granted, outside], revision + 1))
            self.assertEqual(Configuration(configuration.path.parent).value['folders'], [granted, outside])
            # Any conversation now reads it without asking. The settings hold max_folders, so the next card
            # offers only this session; an answer it does not offer is refused, and so is a second answer.
            self.fake.responses.extend([call('call_5', {'path': secret}, name='read_file'),
                                        call('call_6', {'path': str(self.note)}, name='read_file'), answer('Both read.', 'resp_c')])
            events, posted = self.turn(client, [always, {'approved': True, 'scope': 'forever'}, session, session])
            approval, = of(events, 'approval.required')
            self.assertEqual((approval.step_id, approval.arguments_summary, approval.choices),
                             ('call_6', ask_file(self.note), ['session']))
            self.assertEqual([status for status, _ in posted], [400, 422, 200, 404])
            self.assertEqual((posted[0][1], posted[2][1]), ({'detail': '这项审批不提供所选的允许方式'}, {'ok': True, 'decision': 'session'}))
            self.assertEqual([end.status for end in of(events, 'step.end')], ['completed', 'completed'])
        self.assertEqual(self.fake.responses, [])


if __name__ == '__main__':
    unittest.main()
