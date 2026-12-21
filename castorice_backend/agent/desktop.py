"""Resolve Windows desktop requests by name and check the user's per-target approval."""
from __future__ import annotations

import asyncio
import inspect
import re
import subprocess
import unicodedata
from collections.abc import Callable, Iterable
from functools import partial
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from .text import text
from .tools import Rendered, ToolContext, ToolDeclined, ToolError, ToolSpec
from .windows_apps import Target, clean, file_target, folder_entries, installed_apps, launch
from .windows_close import request_close, running_windows

MAX_CHOICES = 8


class AppQuery(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1, max_length=160, description='App display name, abbreviation or part of its name.')


class FolderQuery(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1, max_length=1024, description='Folder name or a full local directory path.')


def _key(name: str) -> str:
    return ''.join(c for c in unicodedata.normalize('NFKC', name).casefold() if c.isalnum() or c in '+#')


def _short_names(name: str) -> set[str]:
    """Allow initials for a group of words at the start of a product name."""
    words = re.findall(r'[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]?[a-z]+|[0-9]+', name)
    return {_key(''.join(w[0] for w in words[:n]) + ''.join(words[n:])) for n in range(2, len(words) + 1)}


def matches(entries: Iterable[Target], query: str, *, folder: bool = False, search: bool = False) -> list[Target]:
    """Rank by display name, aliases and substring. One row per real destination."""
    name = _key(query)
    if not name:
        return []
    best: dict[str, tuple[int, Target]] = {}
    for item in entries:
        if (item.kind == 'folder') != folder:
            continue
        names = [_key(item.name), *map(_key, item.aliases)]
        if name == names[0]:
            rank = 0
        elif name in names[1:] or (not folder and name in _short_names(item.name)):
            rank = 1
        elif len(name) > 1 and any(name in candidate for candidate in names):
            rank = 2 if any(candidate.startswith(name) for candidate in names) else 3
        else:
            continue
        prior = best.get(item.key)
        if prior is None or rank < prior[0]:
            best[item.key] = rank, item
    ranked = sorted(best.values(), key=lambda pair: (pair[0], pair[1].name.casefold(), pair[1].key))
    if not search and ranked and ranked[0][0] <= 1:
        ranked = [pair for pair in ranked if pair[0] <= 1]
    return [item for _, item in ranked]


def _name(raw: str, lang: str, *, folder: bool = False) -> str:
    if not clean(raw) or any(c in raw for c in r'\/:*?"<>|;&' + chr(96)) or '..' in raw:
        raise ToolError(text(lang, 'desktop.name'))
    value = raw.strip().strip('“”‘’「」')
    value = re.sub(r'^(?:我(?:的)?)?桌面(?:上)?的\s*(?=.)', '', value)
    if folder:
        value = re.sub(r'(?<=.)文件夹$', '', value)
    else:
        value = re.sub(r'(?i)\.(exe|lnk)$', '', value)
    if not _key(value):
        raise ToolError(text(lang, 'desktop.name'))
    return value


def _relative_folders(raw: str, roots: list[Target], lang: str) -> list[Target]:
    """Resolve an explicit relative folder under a named root without crawling the directory."""
    base, *parts = re.split(r'[\\/]', raw.rstrip('\\/'))
    if not parts or not clean(raw) or any(part in ('', '.', '..') or ':' in part for part in parts):
        raise ToolError(text(lang, 'desktop.no_folder'))
    name = _key(_name(base, lang, folder=True))
    found = {}
    for root in roots:
        if name not in map(_key, (root.name, *root.aliases)):
            continue
        child = file_target(parts[-1], Path(root.location).joinpath(*parts), folder=True)
        if child:
            found[child.key] = child
    return list(found.values())


def _direct_request(prompt: str, target: Target, folder_path: str = '') -> bool:
    """Only reuse a grant for an explicit user command naming this destination.

    A tool call induced by a web page, an attachment or ambiguous shorthand still needs a card.
    """
    if not prompt or '\n' in prompt.strip():
        return False
    command = _key(prompt)
    action = re.match(
        r'^(?:遐蝶|麻烦|请你?|帮我|给我|帮忙|再|现在|可以|能不能|能否)*'
        r'(?:打开|启动|运行|开启|开一下|调起)(?:一下)?(?:(?:我的?|在)?桌面(?:上)?的)?'
        r'|^(?:please)?(?:open|start|launch|run)', command)
    if not action:
        return False
    subject = command[action.end():]
    names = {_key(target.name), *map(_key, target.aliases)}
    if target.kind == 'folder':
        names.add(_key(target.location))
        if folder_path:
            names.add(_key(folder_path))
        suffixes = ('', '文件夹', '目录', 'folder')
    else:
        names.update(_short_names(target.name))
        suffixes = ('', 'exe', '应用', '软件', '游戏', 'app')
    return any(subject in (name + suffix + ending, 'the' + name + suffix + ending) for name in names if name
               for suffix in suffixes for ending in ('', '吧', '吗', '谢谢', 'please'))


def close_request(prompt: str) -> str | None:
    """Only direct single-app requests. Never infer a target from a document or window title."""
    if len(prompt) > 200 or '\n' in prompt.strip():
        return None
    match = re.fullmatch(
        r'(?:(?:遐蝶|请你?|麻烦|帮我|给我|帮忙|现在|正常)\s*)*'
        r'(?:(?:退出|关闭|关掉)(?:一下)?\s*(.+?)|把\s*(.+?)\s*(?:退出|关闭|关掉)|'
        r'(?:please\s+)?(?:quit|exit|close)\s+(.+?))(?:吧|谢谢)?[。！!]*', prompt.strip(), re.I)
    if not match:
        return None
    name = next(value for value in match.groups() if value).strip().strip('「」“”"')
    name = re.sub(r'\.exe$', '', name, flags=re.I)
    if (not re.fullmatch(r'[\w .+#·()-]{1,100}', name) or '..' in name or name.isdecimal()
            or re.search(r'所有|全部|不要|禁止|别关|然后|并且|强制|账号|登录|网页|文件夹|窗口|进程|'
                         r'\b(?:all|and|force|process|pid|window|tab)\b', name, re.I)):
        return None
    return name if _key(name) else None


async def _close_app(context: ToolContext, args: AppQuery, *, catalog: Callable[[], list[Target]]) -> dict:
    lang = context.lang
    name = close_request(context.user_prompt)
    if not name or _key(name) != _key(_name(args.name, lang)):
        raise ToolError(text(lang, 'close.direct'))
    if context.turn_state.get('close.attempted'):
        raise ToolDeclined()
    context.turn_state['close.attempted'] = True
    try:
        windows = await asyncio.to_thread(running_windows)
    except OSError:
        raise ToolError(text(lang, 'close.failed')) from None
    choices = [w for w in windows if _key(w.name) == _key(name)]
    if not choices and windows:
        # An installed shortcut may have a localized name. Require an exact name or initials
        # and the same executable path. A document caption is never an application alias.
        try:
            entries = await asyncio.to_thread(catalog)
        except (OSError, ValueError, subprocess.SubprocessError):
            raise ToolError(text(lang, 'desktop.catalog')) from None
        paths = {Path(item.location) for item in entries if item.kind == 'app'
                 and _key(name) in {_key(item.name), *_short_names(item.name)}}
        choices = [w for w in windows if Path(w.path) in paths]
    if not choices:
        raise ToolError(text(lang, 'close.none', name=name))
    if len(choices) > MAX_CHOICES:
        raise ToolError(text(lang, 'desktop.narrow', count=len(choices)))
    if len(choices) == 1:
        target = choices[0]
        await context.approve(text(lang, 'close.ask', target=target.label), choices=('once',))
    else:
        index = await context.approve(text(lang, 'close.choose'), choices=('once',),
                                      targets=[w.label for w in choices])
        target = choices[int(index)]
    try:
        status = await asyncio.to_thread(request_close, target)
    except OSError:
        raise ToolError(text(lang, 'close.failed')) from None
    if status == 'menu_unavailable':
        raise ToolError(text(lang, 'close.menu_unavailable', name=target.name))
    if status == 'changed':
        raise ToolError(text(lang, 'close.changed'))
    return {'name': target.name, 'status': status}


def desktop_tools(folders: Callable[[], Iterable[str]], *,
                  allowed: Callable[[Target], bool] | None = None,
                  grant: Callable[[Target], bool] | None = None,
                  catalog: Callable[[], list[Target]] = installed_apps,
                  directories: Callable[[tuple[str, ...]], list[Target]] = folder_entries,
                  dispatch: Callable[..., object] = launch) -> tuple[ToolSpec, ...]:
    async def inventory(context: ToolContext) -> list[Target]:
        # Share one snapshot across parallel calls, and refresh on the next user turn.
        state = context.turn_state
        async with state.setdefault('desktop.lock', asyncio.Lock()):
            if 'desktop.apps' not in state:
                try:
                    state['desktop.apps'] = await asyncio.to_thread(catalog)
                except (OSError, ValueError, subprocess.SubprocessError):
                    raise ToolError(text(context.lang, 'desktop.catalog')) from None
            return state['desktop.apps']

    async def search_apps(context: ToolContext, args: AppQuery) -> dict:
        query = _name(args.name, context.lang)
        items = matches(await inventory(context), query, search=True)
        return {'apps': [item.name for item in items[:MAX_CHOICES]], 'count': len(items)}

    async def confirm(context: ToolContext, items: list[Target], *, folder: bool, folder_path: str = '') -> dict:
        lang = context.lang
        popup = context.turn_state.get('paired.launch') if not folder else None
        if popup and popup.provisional and (not items or len(items)>MAX_CHOICES):
            raise ToolError('本次未能安全确认启动目标，没有启动应用。' if lang=='zh-CN' else 'No verified launch target.')
        if not items:
            raise ToolError(text(lang, 'desktop.no_folder' if folder else 'desktop.no_app'))
        if len(items) > MAX_CHOICES:
            raise ToolError(text(lang, 'desktop.narrow', count=len(items)))
        # Reserve before yielding to approval. Aliases and repeated calls in a model response
        # must not start the same destination twice or prompt again after the user declined it.
        seen = context.turn_state.setdefault('desktop.requested', set())
        refused = context.turn_state.setdefault('desktop.refused', set())
        keys = {item.key for item in items}
        if refused.intersection(keys):
            raise ToolDeclined()
        if seen.intersection(keys):
            return {'status': 'duplicate'}
        seen.update(keys)
        chat = context.turn_state.get('chat.presenter')
        if chat and not folder:
            chat.targets[context.call_id] = tuple((t.name,t.location) for t in items)
        persistent = grant if not context.turn_state.get('paired.application') else None
        choices = ('always', 'once') if persistent else ('once',)
        automatic = False
        try:
            if len(items) == 1:
                target = items[0]
                automatic = bool(not context.turn_state.get('paired.application') and allowed and allowed(target)
                                 and _direct_request(context.user_prompt, target, folder_path))
                if popup:
                    automatic = await popup.reusable(context.user_prompt, target)
                    if popup.remember_key:
                        choices = ('always','once')
                        persistent = lambda _: popup.request_save()
                if not automatic:
                    await context.approve(text(lang, 'desktop.open' if folder else 'desktop.launch', target=target.label),
                                          choices=choices, always=partial(persistent, target) if persistent else None)
            else:
                selected = await context.approve(text(lang, 'desktop.choose_folder' if folder else 'desktop.choose_app'),
                                                 choices=choices,
                                                 always=tuple(partial(persistent, item) for item in items) if persistent else None,
                                                 targets=[item.label for item in items])
                target = items[int(selected)]
                seen.difference_update(keys - {target.key})
        except ToolDeclined:
            refused.update(keys)
            raise
        try:
            if target.kind == 'package':
                valid = target in await asyncio.to_thread(catalog)
            else:
                current = await asyncio.to_thread(file_target, target.name, Path(target.location), folder=folder)
                valid = current is not None and (current.key, current.identity) == (target.key, target.identity)
            if popup:
                valid = valid and await popup.valid(target)
            if not valid or (not popup and automatic and allowed and not allowed(target)):
                raise ToolError(text(lang, 'desktop.changed'))
            if dispatch is launch:
                if target.kind == 'app':
                    await context.progress(detail=text(lang,'desktop.observing'))
                def current_scope():
                    guard = context.turn_state.get('desktop.guard')
                    return (not guard or guard()) and (not popup or popup.live())
                if not current_scope():
                    raise ToolError(text(lang, 'desktop.changed'))
                report = await launch(target, guard=current_scope)
            else:
                report = dispatch(target)
                if inspect.isawaitable(report):
                    report = await report
        except (OSError, ValueError, subprocess.SubprocessError):
            raise ToolError(text(lang, 'desktop.failed')) from None
        result = {'name': target.name, 'status': 'requested'}
        if isinstance(report, dict):
            result.update(report)
        if result['status'] in ('exited','failed','denied','changed','unconfirmed','handoff'):
            return result
        if automatic:
            result['approval'] = 'remembered'
        elif popup and popup.persist:
            try:
                result['approval'] = 'saved' if popup.save(target) else 'unsaved'
            except OSError:
                result['approval'] = 'unsaved'
        return result

    async def launch_app(context: ToolContext, args: AppQuery) -> dict:
        query = _name(args.name, context.lang)
        return await confirm(context, matches(await inventory(context), query), folder=False)

    async def open_folder(context: ToolContext, args: FolderQuery) -> dict:
        raw = args.name.strip().strip('"').rstrip('\\/')
        path = Path(raw)
        if path.is_absolute():
            target = await asyncio.to_thread(file_target, path.name, path, folder=True)
            candidates = [target] if target else []
        else:
            roots = await asyncio.to_thread(directories, tuple(folders()))
            if '/' in raw or '\\' in raw:
                candidates = await asyncio.to_thread(_relative_folders, raw, roots, context.lang)
            else:
                query = _name(raw, context.lang, folder=True)
                candidates = matches(roots, query, folder=True)
                if not candidates:
                    candidates = matches(await inventory(context), query, folder=True)
        return await confirm(context, candidates, folder=True, folder_path=raw if '/' in raw or '\\' in raw else '')

    def render_search(output: dict, arguments: dict, lang: str) -> Rendered:
        return Rendered(text(lang, 'desktop.found', count=output['count']), output=output)

    def render_launch(output: dict, arguments: dict, lang: str) -> Rendered:
        if output['status'] == 'duplicate':
            return Rendered(text(lang, 'desktop.duplicate'), output=output)
        status = output['status']
        failed = status in ('exited','failed','denied','changed')
        code = f"0x{output.get('exit_code',0) & 0xffffffff:08X}"
        note = text(lang, 'desktop.' + status, name=output['name'], code=code)
        if output.get('approval') == 'remembered':
            note = ('已使用保存的授权。' if lang == 'zh-CN' else 'Used saved permission. ') + note
        if output.get('approval') == 'saved':
            note += '。已为当前配对记住此程序。' if lang=='zh-CN' else '. Saved for this paired client.'
        if output.get('approval') == 'unsaved':
            note += '。未保存长期授权，下次仍需确认。' if lang=='zh-CN' else '. Permission could not be saved.'
        return Rendered(note, output=output, failed=failed)

    def instructions(lang: str) -> str:
        return text(lang, 'desktop.instructions')

    return (
        ToolSpec('close_app', {'zh-CN': '正在请求退出应用', 'en-US': 'Requesting app exit'},
                 {'zh-CN': '退出应用', 'en-US': 'Quit app'}, risk='local',
                 description='Request a normal close of one explicitly named app window after one-time approval.',
                 parameters=AppQuery, handler=partial(_close_app, catalog=catalog), timeout=32,
                 render=lambda out, args, lang: Rendered(text(lang, 'close.' + out['status'], name=out['name']),
                                                         output=out)),
        ToolSpec('search_apps', {'zh-CN': '正在查找应用', 'en-US': 'Finding apps'},
                 {'zh-CN': '查找应用', 'en-US': 'Find apps'}, risk='local',
                 description='Find Windows apps by name without launching them. Returns up to eight matching names.',
                 parameters=AppQuery, handler=search_apps, render=render_search),
        ToolSpec('launch_app', {'zh-CN': '正在启动应用', 'en-US': 'Launching an app'},
                 {'zh-CN': '启动应用', 'en-US': 'Launch app'}, risk='local',
                 description='Launch a Windows app or game by name. Resolves shortcuts and checks user approval.',
                 parameters=AppQuery, handler=launch_app, render=render_launch, instructions=instructions),
        ToolSpec('open_folder', {'zh-CN': '正在打开文件夹', 'en-US': 'Opening a folder'},
                 {'zh-CN': '打开文件夹', 'en-US': 'Open folder'}, risk='local',
                 description=('Open a folder in Windows File Explorer. Pass only its name for a desktop folder. '
                              'No preliminary lookup or read permission is needed. A full local path also works.'),
                 parameters=FolderQuery, handler=open_folder, render=render_launch, instructions=instructions),
    )
