"""Bind read-only MCP calls to one user-specified Windows path, never a model-provided URI."""
from __future__ import annotations

import re
import stat
import zipfile
from pathlib import Path, PureWindowsPath

from .files import _problem, _secret

LOCAL = frozenset({'filesystem', 'office', 'git'})
OFFICE = {'.docx': 'word/document.xml', '.xlsx': 'xl/workbook.xml', '.pptx': 'ppt/presentation.xml'}
_DRIVE = re.compile(r'(?<![a-zA-Z0-9_])[a-zA-Z]:[\\/](?![\\/])')
_QUOTES = {'"': '"', '“': '”', "'": "'", chr(96): chr(96), '「': '」'}
_PRIVATE = {'settings.json', 'castorice.db', 'castorice.db-wal', 'castorice.db-shm'}


def supplied_path(prompt: str) -> str | None:
    """Pure lexical check for routing. No filesystem access before the approval."""
    matches = list(_DRIVE.finditer(prompt))
    if len(matches) != 1:
        return None
    start = matches[0].start()
    previous = prompt[start - 1] if start else ''
    if previous in _QUOTES:
        end = prompt.find(_QUOTES[previous], start)
        if end < 0:
            return None
        raw = prompt[start:end]
    else:
        if previous and previous in '/\\:':
            return None
        raw = re.split(r'[\s，。！？；,;<>“”"「」]', prompt[start:], maxsplit=1)[0]
    path = PureWindowsPath(raw)
    if (not raw.isprintable() or len(raw) > 900 or not path.is_absolute() or not path.name
            or re.search(r'[<>:"|?*]', raw[2:]) or _problem(raw) or _secret(path.parts)
            or any(p.endswith((' ', '.')) for p in path.parts[1:]) or path.name.lower() in _PRIVATE):
        return None
    return raw


def applicable(server: str, prompt: str) -> bool:
    if server not in LOCAL:
        return True
    raw = supplied_path(prompt)
    if not raw:
        return False
    if server == 'office':
        return Path(raw).suffix.lower() in OFFICE
    if server == 'git':
        return bool(re.search(r'git|仓库|分支|提交记录|commit|branch|repo\b', prompt, re.I))
    return True


def checked_path(path: Path, method: str) -> Path:
    """Reject aliases, junctions and protected paths even after the user approved the display name."""
    if not path.is_absolute() or not path.name or _problem(str(path)) or _secret(path.parts):
        raise ValueError
    if path.name.lower() in _PRIVATE:
        raise ValueError
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError
    if path.resolve(strict=True) != path:
        raise ValueError
    if method.startswith('git_'):
        repo = path / '.git'
        if (not repo.is_dir() or repo.is_symlink() or repo.is_junction() or repo.resolve(strict=True) != repo
                or (repo / 'objects/info/alternates').exists() or (repo / 'commondir').exists()):
            raise ValueError
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError
    elif method == 'read_text_file':
        if info.st_size > 32 * 1024**2:
            raise ValueError
        with path.open('rb') as stream:
            if b'\x00' in stream.read(4096):
                raise ValueError
    elif method == 'convert_to_markdown':
        if path.suffix.lower() not in OFFICE or info.st_size > 20 * 1024**2:
            raise ValueError
    return path


def office_copy(source: Path, folder: Path) -> Path:
    """Only a private local OOXML copy can be handed to the converter."""
    copy = folder / ('document' + source.suffix.lower())
    with source.open('rb') as stream:
        data = stream.read(20 * 1024**2 + 1)
    if len(data) > 20 * 1024**2 or not data.startswith(b'PK\x03\x04'):
        raise ValueError
    copy.write_bytes(data)
    with zipfile.ZipFile(copy) as archive:
        members = archive.infolist()
        if (len(members) > 5000 or sum(item.file_size for item in members) > 100 * 1024**2
                or OFFICE[copy.suffix] not in archive.namelist() or '[Content_Types].xml' not in archive.namelist()
                or any(item.filename.lower().endswith('vbaproject.bin') or item.flag_bits & 1 for item in members)):
            raise ValueError
    return copy
