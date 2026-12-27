"""Fixed Git queries with an isolated Git directory, never the project's executable configuration."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .code_process import Command, execute
from .code_project import ProjectRead, _MAX_FILE, _path, _plain
from .host_languages import _exe
from .tools import ToolError

_GIT_ERROR = '无法安全检查 Git，请选择标准本地仓库根目录。 / Cannot inspect this local Git repository safely.'
_OID = re.compile(r'[0-9a-f]{40}')


def _metadata(repo: Path, name: str, size: int = 2048) -> str:
    path = _path(repo, name)
    if _plain(path, folder=False).st_size > size:
        raise ToolError(_GIT_ERROR)
    with path.open('rb') as stream:
        return stream.read(size + 1).decode('utf-8').strip()


def _head(repo: Path) -> str:
    head = _metadata(repo, 'HEAD')
    if _OID.fullmatch(head):
        return head
    if not head.startswith('ref: refs/heads/'):
        raise ToolError(_GIT_ERROR)
    ref = head.removeprefix('ref: ')
    if _path(repo, ref, missing=True).exists():
        head = _metadata(repo, ref)
        if not _OID.fullmatch(head):
            raise ToolError(_GIT_ERROR)
        return head
    if (repo / 'packed-refs').exists():
        for line in _metadata(repo, 'packed-refs', 4 * 1024**2).splitlines():
            oid, _, name = line.partition(' ')
            if name == ref and _OID.fullmatch(oid):
                return oid
    return 'ref: refs/heads/unborn'


def _isolate(root: Path, scratch: Path) -> dict[str, str]:
    """Use only the HEAD object id, object database and index. Neither user nor repository
    config, hooks, filters, pagers, credential helpers or linked worktrees enter the query."""
    repo = root / '.git'
    _plain(repo, folder=True)
    objects = _path(repo, 'objects')
    _plain(objects, folder=True)
    for name in ('commondir', 'objects/info/alternates', 'objects/info/http-alternates'):
        if _path(repo, name, missing=True).exists():
            raise ToolError(_GIT_ERROR)
    for name in ('objects/info', 'objects/pack'):
        path = _path(repo, name, missing=True)
        if path.exists():
            _plain(path, folder=True)
    (scratch / 'refs').mkdir()
    (scratch / 'HEAD').write_text(_head(repo) + '\n', encoding='ascii')
    index = _path(repo, 'index', missing=True)
    if index.exists():
        if _plain(index, folder=False).st_size > 32 * 1024**2:
            raise ToolError(_GIT_ERROR)
        shutil.copyfile(index, scratch / 'index')
    env = {name: os.environ[name] for name in ('SystemRoot', 'WINDIR', 'TEMP', 'TMP') if name in os.environ}
    return dict(env, GIT_DIR=str(scratch), GIT_WORK_TREE=str(root), GIT_OBJECT_DIRECTORY=str(objects),
                GIT_OPTIONAL_LOCKS='0', GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM='1',
                GIT_TERMINAL_PROMPT='0', GIT_ALLOW_PROTOCOL='', GIT_NO_LAZY_FETCH='1', GIT_NO_REPLACE_OBJECTS='1',
                GIT_LITERAL_PATHSPECS='1', HOME=str(scratch), XDG_CONFIG_HOME=str(scratch))


async def inspect_git(root: Path, args: ProjectRead) -> dict:
    exe = _exe('git') if os.name == 'nt' else shutil.which('git')
    if not exe or not Path(exe).is_absolute() or Path(exe).resolve().is_relative_to(root):
        raise ToolError('未找到可信的 Git。 / Git is unavailable.')
    path = _path(root, args.path, missing=True).relative_to(root).as_posix()
    with tempfile.TemporaryDirectory(prefix='castorice-git-') as work:
        env = _isolate(root, Path(work))

        async def git(*options):
            argv = (exe, '--no-pager', '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=' + os.devnull,
                    '-c', 'core.quotepath=false', '-c', 'core.untrackedCache=false', *options)
            try:
                result = await execute(Command(argv, Path(work), env, 6, supervise_tree=True))
            except (OSError, subprocess.SubprocessError):
                raise ToolError(_GIT_ERROR) from None
            if result['status'] not in ('ok', 'output_limit'):
                raise ToolError(_GIT_ERROR)
            return result['stdout'], result['status'] == 'output_limit'

        raw, cut = await git('status', '--porcelain=v1', '-z', '--ignore-submodules=all', '--no-renames',
                             '--untracked-files=normal', '--', path)
        # Never return unfiltered status, partial filenames, or diffs for an entire directory.
        changes = []
        files = []
        oversized = False
        for record in raw.split('\0')[:-1]:
            name = record[3:].removesuffix('/')
            if len(record) < 4 or record[2] != ' ' or '\ufffd' in name or '\\' in name or name == '.':
                continue
            try:
                candidate = _path(root, name, missing=True)
            except (OSError, ToolError):
                continue
            changes.append(dict(status=record[:2], path=name))
            status = record[0] if args.staged else record[1]
            if status not in ' ?!' and not candidate.is_dir():
                if candidate.exists() and candidate.stat().st_size > _MAX_FILE:
                    oversized = True
                else:
                    files.append(name)
        result = dict(action=args.action, path=path, truncated=cut)
        if args.action == 'git_status':
            end = args.start - 1 + args.limit
            return dict(result, changes=changes[args.start - 1:end], truncated=cut or len(changes) > end)
        cut |= oversized
        if not files:
            return dict(result, diff='', staged=args.staged, truncated=cut)
        diff, overflow = await git('diff', '--no-ext-diff', '--no-textconv', '--ignore-submodules=all',
                                   '--no-renames', '--no-color', *(['--cached'] if args.staged else []),
                                   '--', *files[:64])
        return dict(result, diff=diff, staged=args.staged, truncated=cut or overflow or len(files) > 64)
