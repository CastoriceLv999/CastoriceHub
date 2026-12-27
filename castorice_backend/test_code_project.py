"""Offline tests for single-project access. All writes use temporary worktrees."""
import codecs
import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pydantic import ValidationError

from agent.code_project import project_tools, validate_project_root
from agent.engine import Turn
from agent.tools import ToolError
from test_agent_engine import answer, call, collect, of
from test_dashscope_responses import FakeDashScope


class ProjectTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / '示例'
        self.root.mkdir()
        self.read, self.patch, self.undo = project_tools(self.root, 'client-a')
        self.ctx = SimpleNamespace(message_id='1', lang='zh-CN')

    def test_canonical_temp_below_profile(self):
        from unittest.mock import patch
        temp = self.base / 'AppData' / 'Local' / 'Temp'
        example = temp / 'temporary-project'
        example.mkdir(parents=True)
        # A different spelling of TEMP must not change which directory is trusted.
        with patch.object(tempfile, 'gettempdir', return_value=str(temp / '..' / 'Temp')):
            self.assertEqual(validate_project_root(example), example)
            with self.assertRaises(ValueError):
                validate_project_root(temp)
            with self.assertRaises(ValueError):
                validate_project_root(temp.parent)
            nested = example / 'AppData'
            nested.mkdir()
            with self.assertRaises(ValueError):
                validate_project_root(nested)

    async def inspect(self, action, **kwargs):
        return await self.read.handler(self.ctx, self.read.parameters(action=action, **kwargs))

    def edit(self, path, content, before=None):
        return dict(path=path, sha256=hashlib.sha256(before).hexdigest() if before is not None else 'new',
                    content=content)

    async def apply(self, *edits):
        args = self.patch.parameters(changes=list(edits))
        review = self.patch.approval_preview(args, 'zh-CN')
        return review, await self.patch.handler(self.ctx, args)

    async def revert(self):
        args = self.undo.parameters()
        review = self.undo.approval_preview(args, 'zh-CN')
        return review, await self.undo.handler(self.ctx, args)

    async def test_read_list_search_and_bounds(self):
        (self.root / 'src').mkdir()
        data = 'def foo():\r\n    return 12\r\n'.encode()
        (self.root / 'src/main.py').write_bytes(data)
        (self.root / '.env').write_text('foo')
        (self.root / 'settings.json').write_text('foo')
        (self.root / 'x').write_bytes(b'\0foo')
        got = await self.inspect('list')
        self.assertEqual([e['path'] for e in got['entries']], ['src', 'x'])
        self.assertTrue((await self.inspect('list', limit=1))['truncated'])
        self.assertEqual((await self.inspect('search', query='foo'))['matches'],
                         [dict(path='src/main.py', line=1, text='def foo():')])
        page = await self.inspect('read', path='src/main.py', limit=1)
        self.assertEqual(page['content'], 'def foo():\n')
        self.assertEqual(page['sha256'], hashlib.sha256(data).hexdigest())
        self.assertTrue(page['truncated'])
        self.assertEqual((await self.inspect('read', path='src/main.py', start=2))['content'], '    return 12\n')
        (self.root / 'big').write_bytes(b'x' * 800_000)
        for path in ('big', 'x'):
            with self.assertRaises(ToolError):
                await self.inspect('read', path=path)
        with self.assertRaises(ValidationError):
            self.read.parameters(action='run', command='anything')

    async def test_protected_paths_and_hardlinks(self):
        private = self.base / 'private'
        private.write_bytes(b'x')
        os.link(private, self.root / 'shared')
        for name in ('../private', '..\\private', 'x/../../private', '.git/config', '.Env.prod', 'id_rsa',
                     'a/foo.pem', 'x/.aws/data', 'castorice.db', 'shared', '.git./x', 'x:ads', 'C:foo',
                     'C:\\x', '//host/share', 'a/\u202efoo', 'nul.txt', 'file.', 'file '):
            with self.subTest(name=name), self.assertRaises(ToolError):
                self.patch.approval_preview(self.patch.parameters(changes=[self.edit(name, 'x')]), 'en-US')
            with self.subTest(name=name), self.assertRaises(ToolError):
                await self.inspect('read', path=name)
        for path in (Path('.'), Path(self.base.anchor), private, self.root / '..', self.root / 'missing'):
            with self.assertRaises(ValueError):
                validate_project_root(path)
        self.assertEqual(private.read_bytes(), b'x')
        with self.assertRaises(ValueError):
            project_tools(self.root, '')

    async def test_directory_replacement_after_review(self):
        source = self.root / 'code'
        source.mkdir()
        outside = self.base / 'private'
        outside.mkdir()
        args = self.patch.parameters(changes=[self.edit('code/x', 'hello')])
        self.patch.approval_preview(args, 'en-US')
        source.rmdir()
        try:
            source.symlink_to(outside, target_is_directory=True)
        except OSError:
            if os.name != 'nt':
                raise
            import _winapi
            _winapi.CreateJunction(str(outside), str(source))
        with self.assertRaises(ToolError):
            await self.patch.handler(self.ctx, args)
        self.assertFalse((outside / 'x').exists())
        self.assertFalse((await self.inspect('list'))['entries'])
        with self.assertRaises(ValueError):
            validate_project_root(source)

    async def test_review_and_undo_whole_turn_across_calls_and_folders(self):
        old = codecs.BOM_UTF8 + b'old\r\n'
        (self.root / 'file').write_bytes(old)
        review, result = await self.apply(self.edit('file', 'after\n', old), self.edit('src/a.py', 'print(2)'))
        self.assertIn('-old\n+after\n', review)
        self.assertIn('+++ b/src/a.py', review)
        self.assertIn('No newline at end of file', review)
        self.assertEqual([f['operation'] for f in result['files']], ['update', 'create'])
        data = codecs.BOM_UTF8 + b'after\r\n'
        self.assertEqual((self.root / 'file').read_bytes(), data)
        await self.apply(self.edit('file', 'third\n', data), self.edit('src/b', ''))
        self.ctx.message_id = '2'
        await self.apply(self.edit('entry', 'latest'))
        self.read, self.patch, self.undo = project_tools(self.root, 'client-a')
        for root, owner in ((self.base, 'client-a'), (self.root, 'client-b')):
            other = project_tools(root, owner)[-1]
            with self.assertRaises(ToolError):
                other.approval_preview(other.parameters(), 'zh-CN')
        _, result = await self.revert()
        self.assertFalse((self.root / 'entry').exists())
        self.assertTrue(result['undo_available'])
        review, result = await self.revert()
        self.assertIn('-third\n+old', review)
        self.assertNotIn('after', review)
        self.assertFalse(result['undo_available'])
        self.assertEqual((self.root / 'file').read_bytes(), old)
        self.assertFalse((self.root / 'src').exists())

    async def test_conflicts_never_clobber_user_changes(self):
        args = self.patch.parameters(changes=[self.edit('first', 'a'), self.edit('second', 'b')])
        with self.assertRaises(ToolError):
            await self.patch.handler(self.ctx, args)
        self.patch.approval_preview(args, 'en-US')
        (self.root / 'second').write_bytes(b'user')
        with self.assertRaises(ToolError):
            await self.patch.handler(self.ctx, args)
        self.assertFalse((self.root / 'first').exists())
        with self.assertRaises(ToolError):
            await self.apply(self.edit('second', 'stale', b'old'))
        await self.apply(self.edit('first', 'a'), self.edit('second', 'b', b'user'))
        undo = self.undo.parameters()
        self.undo.approval_preview(undo, 'en-US')
        (self.root / 'second').write_bytes(b'user again')
        with self.assertRaises(ToolError):
            await self.undo.handler(self.ctx, undo)
        self.assertEqual((self.root / 'first').read_bytes(), b'a')
        with self.assertRaises(ToolError):
            await self.revert()
        self.assertEqual((self.root / 'second').read_bytes(), b'user again')

    async def test_reject_bad_review_and_argument_replay(self):
        for edits in ([self.edit('a', 'x'), self.edit('A', 'y')], [self.edit('a', 'x'), self.edit('a/b', 'y')],
                      [self.edit('a', 'x' * 60_000)], [self.edit('a', 'hidden\u202e')]):
            with self.assertRaises(ToolError):
                await self.apply(*edits)
        args = self.patch.parameters(changes=[self.edit('file', 'new')])
        self.patch.approval_preview(args, 'en-US')
        self.assertNotIn('_review', args.model_dump())
        await self.patch.handler(self.ctx, args)
        with self.assertRaises(ToolError):
            await self.patch.handler(self.ctx, args)

    async def test_io_failure_rolls_back_prior_writes(self):
        (self.root / 'second').write_bytes(b'original')
        with patch('agent.code_project.os.replace', side_effect=PermissionError), self.assertRaises(ToolError):
            await self.apply(self.edit('folder/new', 'a'), self.edit('second', 'b', b'original'))
        self.assertEqual([f.name for f in self.root.iterdir()], ['second'])
        self.assertEqual((self.root / 'second').read_bytes(), b'original')
        with self.assertRaises(ToolError):
            await self.revert()

    async def test_engine_requires_exact_once_before_writing(self):
        edits = [self.edit('first', 'a'), self.edit('second', '末尾' + 'b' * 5000 + '最后')]
        for approve in (False, True):
            fake = FakeDashScope(call('patch', dict(changes=edits), self.patch.name), answer('done'))
            turn = Turn(fake.model(), 'Edit files', tools=[self.patch])

            def decide(event):
                if event.type == 'approval.required':
                    self.assertEqual(event.choices, ['once'])
                    self.assertIn('最后', event.arguments_summary)
                    self.assertFalse((self.root / 'first').exists())
                    turn.decide(event.approval_id, approve, 'once' if approve else None)

            events = await collect(turn, decide)
            self.assertEqual(len(of(events, 'approval.required')), 1, events)
            self.assertEqual((self.root / 'second').exists(), approve)

    @unittest.skipUnless(shutil.which('git'), 'requires Git')
    async def test_git_status_and_filtered_worktree_and_staged_diff(self):
        def git(*args):
            env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}
            env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
            subprocess.run([shutil.which('git'), '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                            '-c', 'core.hooksPath=' + os.devnull, *args], cwd=self.root, env=env, check=True,
                           capture_output=True)

        git('init', '--quiet')
        code = self.root / '项目.py'
        code.write_bytes(b'first\n')
        private = self.root / '.env'
        private.write_bytes(b'private-a\n')
        git('add', '--', '.')
        git('commit', '-qm', 'first')
        code.write_bytes(b'staged\n')
        private.write_bytes(b'private-b\n')
        git('add', '--', '.')
        code.write_bytes(b'worktree\n')
        private.write_bytes(b'private-c\n')
        (self.root / 'new').write_bytes(b'hello\n')
        git('config', 'core.worktree', str(self.base))
        git('config', 'diff.external', 'never-invoke')
        before = (self.root / '.git/index').read_bytes()
        result = await self.inspect('git_status')
        self.assertEqual({row['path'] for row in result['changes']}, {'项目.py', 'new'}, result)
        for staged, expected in ((True, '-first\n+staged'), (False, '-staged\n+worktree')):
            diff = await self.inspect('git_diff', staged=staged)
            self.assertIn(expected, diff['diff'])
            self.assertNotIn('private-', diff['diff'])
            self.assertNotIn('.env', diff['diff'])
        self.assertEqual((self.root / '.git/index').read_bytes(), before)
        (self.root / '.git/objects/info/alternates').write_bytes(b'../outside')
        with self.assertRaises(ToolError):
            await self.inspect('git_status')

    async def test_long_line_continuation(self):
        content = 'a' * 20_000 + '\n' + 'b' * 20_000 + '\nend\n'
        (self.root / 'long').write_bytes(content.encode())
        parts = []
        params = {}
        for _ in range(5):
            item = await self.inspect('read', path='long', **params)
            self.assertLessEqual(len(item['content']), 16_000)
            parts.append(item['content'])
            if not item['truncated']:
                break
            params = dict(start=item['next_start'], column=item['next_column'])
        self.assertEqual(''.join(parts), content)

    async def test_cloud_result_requires_separate_approval(self):
        data = 'LOCAL_CODE_FOR_REVIEW'
        (self.root / 'file').write_bytes(data.encode())
        fake = FakeDashScope(call('read', dict(action='read', path='file'), self.read.name), answer('done'))
        turn = Turn(fake.model(), 'inspect', tools=[self.read], cloud_guard=lambda: True, cloud_results=True)

        def decline(event):
            if event.type == 'approval.required':
                self.assertEqual(event.tool, 'cloud_export')
                self.assertEqual(event.choices, ['once'])
                self.assertIn(data, event.arguments_summary)
                turn.decide(event.approval_id, False)

        events = await collect(turn, decline)
        self.assertEqual(len(of(events, 'approval.required')), 1, events)
        self.assertNotIn(data, str(fake.requests))

    async def test_invalid_preview_does_not_ask_or_modify(self):
        (self.root / 'file').write_bytes(b'user')
        args = dict(changes=[self.edit('file', 'overwrite', b'stale')])
        fake = FakeDashScope(call('patch', args, self.patch.name), answer('done'))
        turn = Turn(fake.model(), 'edit', tools=[self.patch])

        def decline(event):
            if event.type == 'approval.required':
                turn.decide(event.approval_id, False)

        events = await collect(turn, decline)
        self.assertFalse(of(events, 'approval.required'))
        self.assertEqual(of(events, 'step.end')[0].status, 'failed', events)
        self.assertEqual((self.root / 'file').read_bytes(), b'user')

    async def test_undo_requires_a_new_approval(self):
        await self.apply(self.edit('file', 'keep'))
        fake = FakeDashScope(call('undo', {}, self.undo.name), answer('done'))
        turn = Turn(fake.model(), 'undo', tools=[self.undo])

        def decline(event):
            if event.type == 'approval.required':
                self.assertEqual(event.choices, ['once'])
                self.assertIn('-keep', event.arguments_summary)
                turn.decide(event.approval_id, False)

        events = await collect(turn, decline)
        self.assertEqual(len(of(events, 'approval.required')), 1, events)
        self.assertEqual((self.root / 'file').read_bytes(), b'keep')

    async def test_refuse_to_extend_turn_after_external_edit(self):
        await self.apply(self.edit('first', 'new'))
        (self.root / 'first').write_bytes(b'external')
        with self.assertRaises(ToolError):
            await self.apply(self.edit('other', 'new'))
        self.assertEqual((self.root / 'first').read_bytes(), b'external')
        self.assertFalse((self.root / 'other').exists())

    async def test_scope_and_review_are_not_transferable(self):
        args = self.patch.parameters(changes=[self.edit('file', 'new')])
        self.patch.approval_preview(args, 'en-US')
        _, other, _ = project_tools(self.root, 'client-b')
        with self.assertRaises(ToolError):
            await other.handler(self.ctx, args)
        self.assertFalse((self.root / 'file').exists())
        self.patch.approval_preview(args, 'en-US')
        self.root.rename(self.base / 'moved')
        self.root.mkdir()
        with self.assertRaises(ToolError):
            await self.patch.handler(self.ctx, args)
        self.assertFalse((self.root / 'file').exists())
