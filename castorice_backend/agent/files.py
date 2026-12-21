"""File tools: `list_folder` and `read_file`. They never change a file.

Folders the user granted in Settings → Data and privacy open without asking. For any other location
the tool asks the user first (`ToolContext.approve()`), with three answers:
- "Always allow" adds the folder to the granted folders in the settings. For a file, that is the
  folder that holds it, and the card says so. It is not offered for a whole drive, or when the
  settings already hold the most folders they can.
- "Allow for this session" lasts for the conversation while the backend runs, and is never saved.
  For `list_folder` it covers the folder with its files and subfolders; for `read_file`, that one
  file. The model is told to list a folder first when it needs several files from it, so that one
  answer is enough.
- "Deny". A location the user declined is declined again without asking for the rest of the turn,
  so a model that retries cannot fill the page with approval cards.
A path may start with ~, the user's home folder. The model's note also names the user's Desktop,
Documents and Downloads folders, where Windows keeps them, so the model need not guess their paths;
opening them still asks first. The note tells the model that calling a tool is what asks the user:
a small model otherwise answered "I need your permission" without calling one, and no card appeared.

Some paths are refused without asking:
- network paths, device names and alternate data streams;
- whole drives;
- names that usually hold secrets (.env, .ssh, .git, private keys, AppData and the like). Below a
  granted or approved folder they are left out of listings and cannot be read; outside such a
  folder, any of them in the path refuses it. Granting such a folder in the settings means the user
  wants it read.
- the app's own settings file.

Each path is checked as written and again after Windows has followed links and junctions. What is
opened, and what an approval names, is the resolved path.

PDF, Word and Excel files go through the same extractor as uploads (main.py). Other files are read
as text when they look like text: UTF-8, UTF-16 or GB18030. Long text comes back in pages of
characters; the model asks for the next page with `start`.

Like tools.py, this module does not import Pydantic AI.
"""
from __future__ import annotations

import asyncio
import codecs
import ctypes
import difflib
import fnmatch
import functools
import os
import re
import threading
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, Field

from .text import text
from .tools import Rendered, Source, ToolContext, ToolDeclined, ToolError, ToolSpec

DEFAULT_CHARS = 6000
"""About 4,000 to 6,000 tokens: a page fits a local model's 32K context with room to spare."""
MIN_CHARS = 200
MAX_CHARS = 20000
MAX_TEXT_BYTES = 8 * 1024 * 1024
"""Only this much of a longer text file is read."""
MAX_DOCUMENT_BYTES = 64 * 1024 * 1024
DEFAULT_ENTRIES = 100
MAX_ENTRIES = 300
MAX_DEPTH = 4
"""How many levels below the listed folder a recursive listing shows."""
MAX_SCANNED = 5000
"""Entries a recursive listing looks at before it stops, so a huge tree cannot stall the turn."""
CACHE_SIZE = 8
MAX_CACHED_CHARS = 2_000_000
DOCUMENT_TYPES = frozenset({'.pdf', '.docx', '.xlsx', '.xls'})
IMAGE_TYPES = frozenset({'.png', '.jpg', '.jpeg', '.webp', '.bmp', '.tif', '.tiff'})
TEAM_SCOPE = 'files.team_scope'
TEAM_READS = 'files.team_reads'
TEAM_BATCH = 'files.team_batch'
MAX_GRANTED = 1000
"""The most folders the settings hold (configuration.MAX_FOLDERS); main.py passes the real limit."""
MAX_NOTED = 30
"""The most granted folders the model's instructions name; it lists the others with list_folder."""
APPROVED = 'files.approved'
"""Key in `ToolContext.session_state`: what the user allowed for this session, as (resolved path, is a folder)."""
DECLINED = 'files.declined'
"""Key in `ToolContext.turn_state`: what the user declined in this turn, in the same form."""
ROOTS = 'files.roots'
"""Key in `ToolContext.turn_state`: the granted folders as resolved for this turn, with the list they came from.
Resolving takes about a millisecond per folder on Windows, so a turn does it once, and again only if the
settings change."""

_SECRET_FOLDERS = frozenset({'.ssh', '.gnupg', '.aws', '.azure', '.kube', '.docker', '.git', 'appdata'})
_SECRET_FILES = re.compile(r'''(?ix)^(
      \.env(\..*)?
    | .*\.(pem|key|p12|pfx|jks|keystore|kdbx|ppk)
    | id_(rsa|dsa|ecdsa|ed25519)
    | \.git-credentials | [._]netrc | \.npmrc | \.pypirc | \.pgpass
    | credentials(\.json)? | client_secret.*\.json
)$''')
_NOISE_FOLDERS = frozenset({'node_modules', '__pycache__', '.venv', 'venv', '.mypy_cache', '.pytest_cache', '.tox',
                            '.idea', '.vs'})
"""Listed, but a recursive listing does not look inside them."""
_RESERVED = re.compile(r'(?i)^(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³]|conin\$|conout\$) *(\..*)?$')
"""Windows device names, also with an extension and spaces before it: "nul.txt" and "COM1 .log" open the device."""
_SYSTEM_ATTRIBUTE = 0x4
"""FILE_ATTRIBUTE_SYSTEM: desktop.ini, Thumbs.db and the like."""
_BOMS = ((codecs.BOM_UTF8, 'utf-8-sig'), (codecs.BOM_UTF16_LE, 'utf-16'), (codecs.BOM_UTF16_BE, 'utf-16'))
_WINDOWS = os.name == 'nt'


def _clamped(low: int, high: int):
    """Moves a number into range instead of rejecting it: a rejected argument costs a small model a retry."""

    def clamp(value: Any) -> Any:
        if isinstance(value, str) and value.strip().isdigit():
            value = int(value)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return int(max(low, min(high, value)))
        return value

    return BeforeValidator(clamp)


class ListFolder(BaseModel):
    path: str = Field(default='', max_length=1000, description=(
        'Full path of the folder; ~ is the user\'s home folder. Omit it to start from the folders the user granted.'))
    pattern: str = Field(default='', max_length=200, description=(
        'Only names that match, such as "*.pdf" or "*报告*". Without * or ?, names that contain it. Not case-sensitive.'))
    recursive: bool = Field(default=False, description=f'Also list what is inside subfolders, up to {MAX_DEPTH} levels down.')
    limit: Annotated[int, _clamped(1, MAX_ENTRIES)] = Field(default=DEFAULT_ENTRIES, ge=1, le=MAX_ENTRIES,
                                                             description='The most entries to return.')


class ReadFile(BaseModel):
    path: str = Field(min_length=1, max_length=1000, description=(
        'Full path of the file, as list_folder shows it; ~ is the user\'s home folder.'))
    start: Annotated[int, _clamped(0, 10**9)] = Field(default=0, ge=0, description=(
        'Character position to start at: 0, or next_start from the previous read.'))
    max_chars: Annotated[int, _clamped(MIN_CHARS, MAX_CHARS)] = Field(default=DEFAULT_CHARS, ge=MIN_CHARS, le=MAX_CHARS,
                                                                      description='How many characters to read.')


@dataclass(frozen=True)
class _Root:
    path: Path
    """As granted, which is how paths are shown."""
    real: Path
    """With links and junctions followed."""


@dataclass(frozen=True)
class _Found:
    path: Path
    """As shown to the model and the user."""
    real: Path
    """What is opened."""
    allowed: bool
    """In a granted folder, or allowed by the user in this turn."""


@dataclass(frozen=True)
class _Access:
    """What one call may open without asking."""

    roots: list[_Root]
    approved: list[tuple[Path, bool]]
    limited: bool = False

    def allows(self, real: Path) -> bool:
        return any(_within(real, root.real) for root in self.roots) or _covered(real, self.approved)

    def bases(self, resolved: bool) -> list[Path]:
        """The folders whose contents may be opened: granted (as written or resolved) and approved."""
        return [root.real if resolved else root.path for root in self.roots] + [path for path, folder in self.approved if folder]


@dataclass(frozen=True)
class TeamTarget:
    path: Path
    real: Path
    folder: bool
    allowed: bool
    save: Callable[[], bool | None] | None


@dataclass(frozen=True, kw_only=True)
class FileTool(ToolSpec):
    """Only the parent can turn locations in the user's question into permission requests."""
    targets: Callable[[str, dict, str], list[TeamTarget]]


def named_paths(question: str, common: Iterable[tuple[str, Path]], roots: Iterable[Path]) -> list[Path]:
    """Use the user's literal path or a named child of a known folder. Never scan a parent for guesses."""
    paths = []
    quoted = re.compile(r"""["“「『‘'\x60]([^"”」』’'\x60\r\n]+)["”」』’'\x60]""")
    for match in quoted.finditer(question):
        raw = match[1].strip()
        if Path(raw).is_absolute() and not _problem(raw):
            paths.append(Path(raw))
    # Quoting is required for absolute paths containing spaces. Do not also match a prefix inside quotes.
    bare = r'(?<![a-zA-Z0-9_/\\])(?:[a-zA-Z]:[\\/]|~/)' if _WINDOWS else r'(?<![\w/])~?/(?!/)'
    unquoted = re.sub(r'^/(?:team|files)\s+', '', quoted.sub(' ', question), flags=re.I)
    for match in re.finditer(bare + r'[^"”」』’\s,;，。；、!?！？<>|]+', unquoted):
        raw = match[0].rstrip('.,)')
        if not _problem(raw):
            paths.append(Path(raw).expanduser())
    labels = {'desktop': r'桌面|desktop', 'documents': r'文档目录|我的文档|documents', 'downloads': r'下载目录|下载文件夹|downloads'}
    for key, parent in common:
        if key not in labels:
            continue
        marker = rf'(?:{labels[key]})\s*(?:上)?\s*(?:的|下的|下)?\s*'
        name = r'(?:[「『“"]([^」』”"\r\n]+)[」』”"]|([^\\/，。；\s「」“”]+?)(?=文件夹|目录)|[\\/]([\w .-]+?)(?=\s+folder|[，。；\n]|$))'
        for match in re.finditer(r'(?<![\\/])' + marker + name, question, re.I):
            raw = next(s.strip() for s in match.groups() if s is not None)
            part = Path(raw)
            if raw and raw not in ('.', '..') and not part.anchor and '..' not in part.parts and not _problem(raw):
                paths.append(parent / part)
    if not paths:
        # A named existing grant can be reused without exposing unrelated grants to a worker.
        roots = list(roots)
        for root in roots:
            if sum(p.name.casefold() == root.name.casefold() for p in roots) == 1 and re.search(
                    r'["“「『]' + re.escape(root.name) + r'["”」』]\s*(?:文件夹|目录|folder)', question, re.I):
                paths.append(root)
    return list(dict.fromkeys(paths))


# ---------------------------------------------------------------- the user's common folders
_KNOWN_FOLDERS = (('desktop', 'B4BFCC3A-DB2C-424C-B029-7FE99A87C641', 'Desktop'),
                  ('documents', 'FDD39AD0-238F-46AF-ADB4-6C85480369C7', 'Documents'),
                  ('downloads', '374DE290-123F-4565-9164-39C4925E467B', 'Downloads'))
"""The folders the model's note names, so that it need not guess where they are: (key, Windows
KNOWNFOLDERID, usual name in the home folder)."""


def known_folders() -> list[tuple[str, Path]]:
    """The user's Desktop, Documents and Downloads folders that exist, where Windows keeps them: they may
    have been moved, for example into OneDrive. Elsewhere, the folders of those names in the home folder.
    Naming them grants nothing: opening one asks the user like any other location."""
    found: list[tuple[str, Path]] = []
    for key, folder_id, name in _KNOWN_FOLDERS:
        path = (_known_folder(folder_id) if _WINDOWS else None) or Path(os.path.expanduser('~')) / name
        try:
            if path.is_dir():
                found.append((key, path))
        except (OSError, ValueError):
            continue
    return found


def _known_folder(folder_id: str) -> Path | None:
    """SHGetKnownFolderPath: where Windows keeps a known folder, or None if it cannot say."""
    try:
        shell32, ole32 = _shell()
        pointer = ctypes.c_void_p()
        failed = shell32.SHGetKnownFolderPath(uuid.UUID(folder_id).bytes_le, 0, None, ctypes.byref(pointer))
        try:
            return None if failed or not pointer.value else Path(ctypes.wstring_at(pointer.value))
        finally:
            ole32.CoTaskMemFree(pointer)  # Also after a failure, as the documentation asks.
    except (OSError, AttributeError, ValueError):
        return None


@functools.cache
def _shell() -> tuple[Any, Any]:
    """Private handles, so that the argument types set here do not change ctypes.windll for other code."""
    shell32, ole32 = ctypes.WinDLL('shell32'), ctypes.WinDLL('ole32')
    shell32.SHGetKnownFolderPath.argtypes = (ctypes.c_char_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
    shell32.SHGetKnownFolderPath.restype = ctypes.c_long
    ole32.CoTaskMemFree.argtypes = (ctypes.c_void_p,)
    ole32.CoTaskMemFree.restype = None
    return shell32, ole32


def file_tools(folders: Callable[[], Iterable[str]], extract: Callable[[Path, str], str] | None = None, *,
               protected: Iterable[Path] = (), grant: Callable[[str], bool | None] | None = None,
               max_folders: int = MAX_GRANTED,
               known: Callable[[], Iterable[tuple[str, Path]]] = known_folders) -> tuple[ToolSpec, ...]:
    """`folders` returns the granted folders from the settings. `extract(path, extension)` returns the
    text of a PDF, Word or Excel file ('' when it has none). Files in `protected` are never read.
    `grant(folder)` adds a folder to the settings ("Always allow"); False means it could not. Without
    it, or once `folders` holds `max_folders`, the approval card offers only this session. `known()`
    returns the user's common folders that the model's note names, as ('desktop', 'documents' or
    'downloads', path)."""
    shielded = frozenset(os.path.normcase(os.path.realpath(path)) for path in protected)
    shielded_names = frozenset(os.path.basename(path).lower() for path in shielded)
    cache: OrderedDict[tuple[str, int, int], tuple[str, bool]] = OrderedDict()
    lock = threading.Lock()

    def access(context: ToolContext) -> _Access:
        scope = context.turn_state.get(TEAM_SCOPE)
        if scope is not None:
            return _Access([_Root(t.path, t.real) for t in scope if t.folder],
                           [(t.real, False) for t in scope if not t.folder], limited=True)
        current = tuple(folders())
        resolved = context.turn_state.get(ROOTS)
        if resolved is None or resolved[0] != current:
            resolved = context.turn_state[ROOTS] = (current, granted_roots(current))
        # A copy: "Always allow" adds a folder to this call's list.
        return _Access(list(resolved[1]), context.session_state.setdefault(APPROVED, []))

    def name_hidden(folder_real: Path, name: str) -> bool:
        """For one entry of a folder already found safe: does its own name hide it?"""
        if _secret((name,)):
            return True
        return name.lower() in shielded_names and os.path.normcase(os.path.realpath(folder_real / name)) in shielded

    def hidden(path: Path, real: Path, allowed: _Access) -> bool:
        """Secret names count below the deepest granted or approved folder that holds the path, as written
        and as resolved, so a link cannot rename its way past the check. Outside such folders every name
        in the path counts."""
        if os.path.normcase(str(real)) in shielded:
            return True
        for candidate, resolved in ((path, False), (real, True)):
            base = max((base for base in allowed.bases(resolved) if _within(candidate, base)),
                       key=lambda base: len(str(base)), default=None)
            if _secret(_below(candidate, base) if base is not None else candidate.parts[1:]):
                return True
        return False

    def locate(raw: str, allowed: _Access, lang: str) -> _Found:
        raw = _unquoted(raw)
        if raw[:1] == '~':
            raw = os.path.expanduser(raw)
        problem = _problem(raw) if raw else 'files.bad_path'
        if problem:
            raise ToolError(text(lang, problem, path=raw))
        written = Path(raw)
        if written.is_absolute():
            options = [Path(os.path.normpath(written))]
        elif written.drive or written.root or not allowed.roots:  # C:notes.txt and \notes.txt depend on the current folder.
            raise ToolError(text(lang, 'files.bad_path', path=raw))
        else:  # A relative path is tried in each granted folder in turn.
            options = [Path(os.path.normpath(root.path / written)) for root in allowed.roots]
        if allowed.limited:
            options = [p for p in options if allowed.allows(p) or any(_within(p, r.path) for r in allowed.roots)]
            if not options:
                raise ToolError(text(lang, 'files.scope'))
        path = next((option for option in options if os.path.lexists(option)), options[0])
        try:
            real = Path(os.path.realpath(path))
        except (OSError, ValueError) as exc:
            raise ToolError(text(lang, 'files.unreadable', path=path, reason=_why(exc))) from exc
        if allowed.limited and (not allowed.allows(real) or _problem(str(real))):
            raise ToolError(text(lang, 'files.scope'))
        if hidden(path, real, allowed):
            raise ToolError(text(lang, 'files.protected', path=path))
        return _Found(path, real, allowed.allows(real))

    def missing(found: _Found, allowed: _Access, lang: str) -> ToolError:
        """'Not found', with similar names from the same folder when it may be listed, so a second try can
        get it right. A folder that is not granted or approved is not listed."""
        similar: list[str] = []
        try:
            parent = Path(os.path.realpath(found.real.parent))
            if allowed.allows(parent) and not hidden(found.path.parent, parent, allowed):
                names = [entry.name for entry in os.scandir(parent) if not name_hidden(parent, entry.name)]
                similar = [str(found.path.parent / name)
                           for name in difflib.get_close_matches(found.path.name, names, n=3, cutoff=0.5)]
        except OSError:
            pass
        message = text(lang, 'files.not_found', path=found.path)
        return ToolError(message + text(lang, 'files.similar', names='; '.join(similar)) if similar else message)

    def folder_to_list(args: ListFolder, allowed: _Access, lang: str) -> _Found | None:
        """The folder to list, checked; None for the granted folders themselves."""
        if not args.path.strip():
            if len(allowed.roots) > 1:
                return None
            if not allowed.roots:
                raise ToolError(text(lang, 'files.no_folders'))
            if allowed.limited:
                return locate(str(allowed.roots[0].path), allowed, lang)
            return _Found(allowed.roots[0].path, allowed.roots[0].real, True)
        found = locate(args.path, allowed, lang)
        if not os.path.lexists(found.path):
            raise missing(found, allowed, lang)
        if not os.path.isdir(found.real):
            raise ToolError(text(lang, 'files.not_folder', path=found.path))
        if not found.allowed and found.real.parent == found.real:
            raise ToolError(text(lang, 'files.whole_drive', path=found.path))
        return found

    def file_to_read(args: ReadFile, allowed: _Access, lang: str) -> _Found:
        found = locate(args.path, allowed, lang)
        if not os.path.lexists(found.path):
            raise missing(found, allowed, lang)
        if os.path.isdir(found.real):
            raise ToolError(text(lang, 'files.not_file', path=found.path))
        return found

    def targets(question: str, session: dict, lang: str) -> list[TeamTarget]:
        if not re.search(r'桌面|文档|下载|文件夹|目录|desktop|downloads|documents|folder|[\\/]',
                         question, re.I):
            return []
        allowed = _Access(granted_roots(folders()), list(session.get(APPROVED, ())))
        paths = named_paths(question, known(), allowed.bases(False))
        found_targets: dict[Path, TeamTarget] = {}
        for path in paths:
            if len(str(path)) > 1000 or '..' in path.parts or path.parent == path:
                raise ToolError(text(lang, 'files.scope'))
            found = locate(str(path), allowed, lang)
            if found.real == found.real.parent or _problem(str(found.real)):
                raise ToolError(text(lang, 'files.scope'))
            folder = found.real.is_dir()
            if not folder and not found.real.is_file():
                raise missing(found, allowed, lang)
            save = None
            if (folder and grant and not session.get('session_grants_only')
                    and len(list(folders())) < max_folders):
                save = functools.partial(grant, str(found.real))
            found_targets[found.real] = TeamTarget(found.path, found.real, folder, found.allowed, save)
        return list(found_targets.values())

    def listing(found: _Found | None, args: ListFolder, allowed: _Access, lang: str) -> dict[str, Any]:
        pattern = args.pattern.strip().lower()
        if pattern and not any(mark in pattern for mark in '*?['):
            pattern = f'*{pattern}*'
        if found is None:  # The granted folders. With many of them, the pattern matches any part of the path.
            roots = [root for root in allowed.roots if not pattern or fnmatch.fnmatch(str(root.path).lower(), pattern)]
            truncated = len(roots) > args.limit
            return {'folder': None, 'entries': [_entry(root.path, root.real, folder=True) for root in roots[:args.limit]],
                    'count': min(len(roots), args.limit), 'truncated': truncated,
                    'hint': ('More granted folders exist; narrow down with pattern, which matches any part of the path.'
                             if truncated else 'These are the granted folders; list one of them to see inside.'
                             if roots else 'No granted folder matches the pattern.')}
        entries: list[dict[str, Any]] = []
        truncated, scanned, omitted = False, 0, False
        pending: list[tuple[Path, Path, int]] = [(found.path, found.real, 0)]
        while pending and not truncated:
            shown, real, depth = pending.pop()
            try:
                with os.scandir(real) as scan:
                    items = sorted(scan, key=lambda item: (not _is_folder(item), item.name.lower()))
            except OSError as exc:
                if depth == 0:
                    raise ToolError(text(lang, 'files.unreadable', path=shown, reason=_why(exc))) from exc
                omitted = True
                continue  # A subfolder that cannot be opened is left out.
            below: list[tuple[Path, Path, int]] = []
            for item in items:
                scanned += 1
                if scanned > MAX_SCANNED:
                    truncated = True
                    break
                try:
                    attributes = getattr(item.stat(follow_symlinks=False), 'st_file_attributes', 0)
                except OSError:
                    continue
                if attributes & _SYSTEM_ATTRIBUTE or name_hidden(real, item.name):
                    continue
                path, is_folder = shown / item.name, _is_folder(item)
                if allowed.limited:
                    target = Path(os.path.realpath(item.path))
                    if _problem(str(target)) or not allowed.allows(target) or hidden(path, target, allowed):
                        continue
                    if is_folder and args.recursive and (depth + 1 >= MAX_DEPTH or item.name.lower() in _NOISE_FOLDERS):
                        omitted = True
                if is_folder and args.recursive and depth + 1 < MAX_DEPTH and item.name.lower() not in _NOISE_FOLDERS:
                    target = Path(os.path.realpath(item.path))
                    # A link or junction is followed only while it stays where this call may look.
                    if allowed.allows(target) and not hidden(path, target, allowed):
                        below.append((path, target, depth + 1))
                if pattern and not fnmatch.fnmatch(item.name.lower(), pattern):
                    continue
                if len(entries) >= args.limit:
                    truncated = True
                    break
                entries.append(_entry(path, item, folder=is_folder))
            pending.extend(reversed(below))  # Depth first, in name order.
        truncated = truncated or (allowed.limited and omitted)
        result: dict[str, Any] = {'folder': str(found.path), 'entries': entries, 'count': len(entries), 'truncated': truncated}
        if truncated:
            result['hint'] = 'More entries exist; narrow down with pattern, or list a subfolder.'
        elif not entries:
            result['hint'] = 'No names match the pattern.' if pattern else 'The folder is empty.'
        return result

    def content(found: _Found, lang: str) -> tuple[str, bool]:
        """The file's text, and whether only its first MAX_TEXT_BYTES were read."""
        stat = os.stat(found.real)
        key = (os.path.normcase(str(found.real)), stat.st_mtime_ns, stat.st_size)
        with lock:
            if key in cache:
                cache.move_to_end(key)
                return cache[key]
        extension, name = found.real.suffix.lower(), found.path.name
        if extension in DOCUMENT_TYPES or (extension in IMAGE_TYPES and extract is not None):
            if extract is None:
                raise ToolError(text(lang, 'files.unsupported', name=name))
            if stat.st_size > MAX_DOCUMENT_BYTES:
                raise ToolError(text(lang, 'files.too_large', name=name, size=MAX_DOCUMENT_BYTES // (1024 * 1024)))
            try:
                body, cut = extract(found.real, extension) or '', False
            except Exception as exc:
                raise ToolError(text(lang, 'files.no_text', name=name)) from exc
            if not body.strip():
                raise ToolError(text(lang, 'files.no_text', name=name))
        else:
            with open(found.real, 'rb') as file:
                data = file.read(MAX_TEXT_BYTES + 1)
            cut = len(data) > MAX_TEXT_BYTES
            data = data[:MAX_TEXT_BYTES]
            if _binary(data[:8192]):
                raise ToolError(text(lang, 'files.unsupported', name=name))
            body = _decode(data, cut)
        body = body.replace('\r\n', '\n').replace('\r', '\n')
        if len(body) <= MAX_CACHED_CHARS:
            with lock:
                cache[key] = (body, cut)
                while len(cache) > CACHE_SIZE:
                    cache.popitem(last=False)
        return body, cut

    def reading(found: _Found, args: ReadFile, lang: str) -> dict[str, Any]:
        try:
            body, cut = content(found, lang)
        except OSError as exc:
            raise ToolError(text(lang, 'files.unreadable', path=found.path, reason=_why(exc))) from exc
        total, start = len(body), args.start
        if start and start >= total:
            raise ToolError(text(lang, 'files.past_end', name=found.path.name, total=total))
        end = min(start + args.max_chars, total)
        if end < total:  # End the page at a line break near its end rather than mid-sentence.
            line = body.rfind('\n', start + args.max_chars * 4 // 5, end)
            if line > start:
                end = line + 1
        result: dict[str, Any] = {'path': str(found.path), 'name': found.path.name, 'characters': total,
                                  'start': start, 'end': end, 'text': body[start:end],
                                  'next_start': end if end < total else None}
        if end < total:
            result['more'] = f'{total - end} more characters; call read_file with start={end} to continue.'
        if cut:
            result['note'] = f'Only the first {MAX_TEXT_BYTES // (1024 * 1024)} MB of this file can be read.'
        return result

    async def ask(context: ToolContext, found: _Found, allowed: _Access, folder: bool) -> None:
        """Asks the user for a location outside the granted folders; raises ToolDeclined if they say no."""
        if found.allowed:
            return
        declined: list[tuple[Path, bool]] = context.turn_state.setdefault(DECLINED, [])
        if _covered(found.real, declined):
            raise ToolDeclined(str(found.real))
        lang, home = context.lang, found.real if folder else found.real.parent  # `home` is what "always" grants.
        summary = text(lang, 'files.ask_folder' if folder else 'files.ask_file', path=found.real)
        always = None
        if (grant is not None and not context.session_state.get('session_grants_only')
                and home.parent != home and len(list(folders())) < max_folders):
            always = functools.partial(grant, str(home))
            summary += text(lang, 'files.ask_always_folder' if folder else 'files.ask_always_file', folder=home)
        try:
            decision = await context.approve(summary, choices=('always', 'session') if always else ('session',),
                                             always=always)
        except ToolDeclined:
            declined.append((found.real, folder))
            raise
        if decision == 'always':  # Granted in the settings from now on; this call read them before.
            allowed.roots.append(_Root(home, home))
        else:
            allowed.approved.append((found.real, folder))

    async def list_folder(context: ToolContext, args: ListFolder) -> dict[str, Any]:
        allowed = await asyncio.to_thread(access, context)  # It may check many folders on disk.
        found = await asyncio.to_thread(folder_to_list, args, allowed, context.lang)
        if found is not None:
            await ask(context, found, allowed, folder=True)
        return await asyncio.to_thread(listing, found, args, allowed, context.lang)

    async def read_file(context: ToolContext, args: ReadFile) -> dict[str, Any]:
        batch = context.turn_state.get(TEAM_BATCH)
        if batch is not None and Path(_unquoted(args.path)) not in batch:
            raise ToolError(text(context.lang, 'files.scope'))
        allowed = await asyncio.to_thread(access, context)
        found = await asyncio.to_thread(file_to_read, args, allowed, context.lang)
        await ask(context, found, allowed, folder=False)
        result = await asyncio.to_thread(reading, found, args, context.lang)
        if allowed.limited and TEAM_READS in context.turn_state:
            reads = context.turn_state[TEAM_READS]
            # Count only contiguous text actually returned, including paginated reads.
            spans = reads.setdefault(result['path'], set())
            spans.add((result['start'], result['end'], result['characters'], 'note' in result))
        return {'cite': context.cite(_source(result)), **result}

    def instructions(lang: str) -> str:
        """Tells the model which folders open without asking, where the user's common folders are, and
        that calling a tool on any other location makes the app ask the user. It names at most MAX_NOTED
        granted folders and checks only those exist, without resolving links, so a long list neither fills
        the model's context nor slows the start of the turn."""
        paths: list[Path] = []
        seen: set[str] = set()
        for folder in folders():
            path = _granted_path(folder)
            if path is not None and os.path.normcase(str(path)) not in seen:
                seen.add(os.path.normcase(str(path)))
                paths.append(path)
        shown: list[Path] = []
        checked = 0
        for path in paths:
            if len(shown) == MAX_NOTED:
                break
            checked += 1
            if os.path.isdir(path):
                shown.append(path)
        common = '\n'.join(text(lang, 'folders.item', name=text(lang, f'folders.{key}'), path=path) for key, path in known())
        common = text(lang, 'folders.known', folders=common) if common else ''
        if not shown:
            return text(lang, 'folders.none', known=common)
        listed = '\n'.join(f'- {path}' for path in shown)
        if checked < len(paths):
            listed += text(lang, 'folders.more', more=len(paths) - checked)
        return text(lang, 'folders.list', folders=listed, known=common)

    return (
        FileTool('list_folder', {'zh-CN': '正在查看文件夹', 'en-US': 'Listing a folder'},
                 {'zh-CN': '文件夹浏览', 'en-US': 'Folder listing'}, risk='local', targets=targets,
                 description=('List the files and subfolders of a folder on this computer (read-only). Returns full paths '
                              'to pass to read_file, with sizes in bytes and modification times. Use pattern (such as '
                              '"*.pdf") and recursive to find files in subfolders. Granted folders open at once. For any '
                              'other folder, calling this tool makes the app ask the user on an approval card, so do not '
                              'ask in your reply first; their approval also covers the files and subfolders in it.'),
                 parameters=ListFolder, handler=list_folder, render=_render_listing, timeout=30.0,
                 instructions=instructions),
        FileTool('read_file', {'zh-CN': '正在读取文件', 'en-US': 'Reading a file'},
                 {'zh-CN': '文件读取', 'en-US': 'File reading'}, risk='local', targets=targets,
                 description=('Read a file on this computer (read-only): text, Markdown, code, CSV, JSON, PDF, Word (.docx), '
                              'Excel or local image OCR. Returns up to max_chars characters from start. When next_start is set, more text '
                              'follows: call again with start=next_start if you need it. Files in granted folders open at '
                              'once; for any other file, calling this tool makes the app ask the user on an approval card, so '
                              'do not ask in your reply first. Base the answer on the text and name the file you used.'),
                 parameters=ReadFile, handler=read_file, render=_render_reading, timeout=120.0,
                 instructions=instructions, cites=True),
    )


def granted_roots(folders: Iterable[str]) -> list[_Root]:
    """The granted folders that exist now, without duplicates. Network paths and whole drives are
    skipped, as the settings refuse them."""
    roots: list[_Root] = []
    seen: set[str] = set()
    for folder in folders:
        path = _granted_path(folder)
        if path is None:
            continue
        try:
            if not path.is_dir():
                continue
            real = Path(os.path.realpath(path))
        except (OSError, ValueError):
            continue
        key = os.path.normcase(str(real))
        if key not in seen:
            seen.add(key)
            roots.append(_Root(path, real))
    return roots


# ---------------------------------------------------------------- path checks
def _granted_path(folder: Any) -> Path | None:
    """A granted folder from the settings as a normalized path, or None if it cannot be one: not text, a
    network or device path, relative, or a whole drive. Checked without touching the disk."""
    if not isinstance(folder, str) or not folder.strip() or _problem(folder.strip()):
        return None
    try:
        path = Path(os.path.normpath(folder.strip()))
    except (TypeError, ValueError):
        return None
    return path if path.is_absolute() and path.parent != path else None


def _unquoted(raw: str) -> str:
    """Models sometimes wrap a path in quotes or backticks."""
    raw = raw.strip()
    while len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in '"\'`':
        raw = raw[1:-1].strip()
    return raw


def _problem(raw: str) -> str | None:
    """Why a path is refused before anything is opened: the key of the message, or None."""
    if any(ord(char) < 32 for char in raw):
        return 'files.bad_path'
    if not _WINDOWS:
        return None
    if raw[:2] in ('\\\\', '//', '\\/', '/\\'):  # \\server\share, and the \\?\ and \\.\ device paths
        return 'files.network'
    drive, rest = os.path.splitdrive(raw)
    if ':' in rest:  # An alternate data stream, such as notes.txt:hidden
        return 'files.bad_path'
    if any(_RESERVED.match(part.rstrip(' .')) for part in re.split(r'[\\/]', rest)):
        return 'files.bad_path'
    return None


def _within(path: Path, root: Path) -> bool:
    path_key, root_key = os.path.normcase(str(path)), os.path.normcase(str(root))
    try:
        return os.path.commonpath([path_key, root_key]) == root_key
    except ValueError:  # Different drives
        return False


def _same(path: Path, other: Path) -> bool:
    return os.path.normcase(str(path)) == os.path.normcase(str(other))


def _covered(real: Path, places: Iterable[tuple[Path, bool]]) -> bool:
    """Whether a (folder: True) entry holds `real`, or a (file: False) entry is `real`."""
    return any(_within(real, path) if folder else _same(real, path) for path, folder in places)


def _below(path: Path, root: Path) -> tuple[str, ...]:
    """The names between `root` and `path`; () when `path` is not inside `root`."""
    if not _within(path, root):
        return ()
    relative = os.path.relpath(str(path), str(root))
    return () if relative == os.curdir else Path(relative).parts


def _secret(names: Sequence[str]) -> bool:
    # Windows ignores trailing dots and spaces, so "id_rsa." opens id_rsa.
    return any((name := part.rstrip(' .').lower()) in _SECRET_FOLDERS or _SECRET_FILES.match(name) for part in names)


# ---------------------------------------------------------------- reading
def _binary(sample: bytes) -> bool:
    if sample.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return False
    return b'\x00' in sample


def _decode(data: bytes, cut: bool) -> str:
    """UTF-8 or UTF-16 with a byte order mark, then UTF-8, then GB18030 (older Chinese Windows files).
    When the file was cut short, a character split by the cut is left out."""
    for bom, encoding in _BOMS:
        if data.startswith(bom):
            return codecs.getincrementaldecoder(encoding)(errors='replace').decode(data, final=not cut)
    for encoding in ('utf-8', 'gb18030'):
        try:
            return codecs.getincrementaldecoder(encoding)().decode(data, final=not cut)
        except UnicodeDecodeError:
            continue
    return data.decode('utf-8', errors='replace')


def _is_folder(item: os.DirEntry[str]) -> bool:
    try:
        return item.is_dir()
    except OSError:
        return False


def _entry(path: Path, item: os.DirEntry[str] | Path, *, folder: bool) -> dict[str, Any]:
    entry: dict[str, Any] = {'path': str(path), 'type': 'folder' if folder else 'file'}
    try:
        stat = item.stat()
    except OSError:
        return entry
    if not folder:
        entry['size'] = stat.st_size
    entry['modified'] = datetime.fromtimestamp(stat.st_mtime).strftime('%Y-%m-%d %H:%M')
    return entry


def _why(exc: OSError | ValueError) -> str:
    return getattr(exc, 'strerror', None) or str(exc) or type(exc).__name__


# ---------------------------------------------------------------- rendering
def _render_listing(output: Any, arguments: Mapping[str, Any], lang: str) -> Rendered:
    count = output['count']
    if output['truncated']:
        summary = text(lang, 'files.listed_part', count=count)
    else:
        summary = text(lang, 'files.listed', count=count) if count else text(lang, 'files.empty')
    return Rendered(summary, output=output)


def _render_reading(output: Any, arguments: Mapping[str, Any], lang: str) -> Rendered:
    name, total = output['name'], output['characters']
    if output['start'] == 0 and output['next_start'] is None:
        summary = text(lang, 'files.read', name=name, total=total)
    else:
        summary = text(lang, 'files.read_part', name=name, first=output['start'] + 1, end=output['end'], total=total)
    return Rendered(summary, sources=(_source(output),), output=output)


def _source(reading: Mapping[str, Any]) -> Source:
    """A file read from this computer as a citation. The path is its "quote", which the page shows; it also
    makes every read of one file a single citation."""
    return Source('document', title=reading['name'], quote=reading['path'])
