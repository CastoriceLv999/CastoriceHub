"""Windows desktop catalog and launch boundary. No part of a user request is PowerShell code."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .files import _known_folder, _problem, _secret, known_folders

# Read Windows shortcut metadata in one hidden, noninteractive process. Get-StartApps also
# lists ordinary desktop shortcuts by opaque id. Only packaged app ids are used from that list.
# Skip links with arguments: the handler launches the verified executable, never the link.
_INVENTORY = r"""
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$ErrorActionPreference = 'SilentlyContinue'
$ProgressPreference = 'SilentlyContinue'
$shell = New-Object -ComObject WScript.Shell
if (!$shell) { exit 1 }
function Get-CatalogEntries {
    foreach ($id in 'DesktopDirectory','CommonDesktopDirectory','Programs','CommonPrograms') {
        $root = [Environment]::GetFolderPath($id)
        if ($root -notmatch '^[A-Za-z]:\\') { continue }
        $queue = New-Object 'System.Collections.Generic.Queue[string]'
        $queue.Enqueue($root)
        while ($queue.Count) {
            foreach ($item in Get-ChildItem -LiteralPath $queue.Dequeue()) {
                if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
                if ($item.PSIsContainer) {
                    if ($id -like '*Programs') { $queue.Enqueue($item.FullName) }
                } elseif ($item.Extension -eq '.exe') {
                    @{ name=$item.BaseName; path=$item.FullName }
                } elseif ($item.Extension -eq '.lnk') {
                    $link = $shell.CreateShortcut($item.FullName)
                    if ($link.TargetPath -and !$link.Arguments) {
                        @{ name=$item.BaseName; path=$link.TargetPath }
                    }
                }
            }
        }
    }
    foreach ($root in 'HKCU:\Software','HKLM:\Software','HKLM:\Software\WOW6432Node') {
        $base = "$root\Microsoft\Windows\CurrentVersion\App Paths"
        foreach ($key in Get-ChildItem -LiteralPath $base) {
            $path = $key.GetValue('')
            if ($path -is [string] -and $key.PSChildName -like '*.exe') {
                @{ name=[IO.Path]::GetFileNameWithoutExtension($key.PSChildName); path=$path.Trim('"') }
            }
        }
    }
    foreach ($app in Get-StartApps) {
        if ($app.AppID -like '*!*') { @{ name=$app.Name; package=$app.AppID } }
    }
}
ConvertTo-Json -Compress -InputObject @(Get-CatalogEntries)
"""

_PACKAGE = re.compile(r'[A-Za-z0-9.-]{1,50}_[A-Za-z0-9]{13}![A-Za-z0-9.-]{1,64}')
_MAINTENANCE = re.compile(
    r'卸载|反安装|解除安装|安装程序|unins(?:tall|\d)|unwise|(?:^|[\s._-])(?:setup|install(?:er)?|remove)(?:$|[\s._-])',
    re.I)
_HOSTS = frozenset("""
    cmd conhost powershell powershell_ise pwsh wt windowsterminal wsl bash sh mshta reg regedit
    wscript cscript rundll32 regsvr32 msiexec explorer installutil control shutdown taskkill
    python pythonw py node java javaw dotnet
""".split())


@dataclass(frozen=True)
class Target:
    name: str
    location: str
    kind: Literal['app', 'package', 'folder']
    aliases: tuple[str, ...] = ()
    identity: tuple[int, ...] = ()

    @property
    def key(self) -> str:
        return os.path.normcase(self.location)

    @property
    def grant_id(self) -> str:
        """Bind approval to the action and resolved object. A shortcut name carries no permission."""
        data = json.dumps([self.kind, self.key, self.identity], ensure_ascii=True)
        return hashlib.sha256(data.encode('ascii')).hexdigest()

    @property
    def label(self) -> str:
        return f'{self.name}\n{self.location}'


def clean(value: str) -> bool:
    return bool(value.strip()) and len(value) <= 1024 and not any(
        unicodedata.category(c) in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp') for c in value)


def _local(path: Path) -> bool:
    raw = str(path)
    if not path.is_absolute() or not clean(raw) or _problem(raw) or '..' in path.parts:
        return False
    if os.name == 'nt':
        import ctypes
        # A mapped network drive can look like an ordinary drive letter.
        return ctypes.windll.kernel32.GetDriveTypeW(path.anchor) in (2, 3, 6)
    return True


def file_target(name: str, path: Path, *, folder: bool, aliases: tuple[str, ...] = ()) -> Target | None:
    """Canonicalize a local target and pin its identity for the duration of the approval."""
    if not clean(name) or not _local(path):
        return None
    try:
        real = path.resolve(strict=True)
        if not _local(real):
            return None
        info = real.stat()
    except (OSError, ValueError, RuntimeError):
        return None
    identity = (info.st_dev, info.st_ino, getattr(info, 'st_birthtime_ns', 0))
    if folder:
        if not stat.S_ISDIR(info.st_mode) or _secret(path.parts) or _secret(real.parts):
            return None
        return Target(name, str(real), 'folder', aliases, identity)
    if not stat.S_ISREG(info.st_mode) or any(
        p.suffix.lower() != '.exe' or p.stem.casefold() in _HOSTS or _MAINTENANCE.search(p.stem)
        for p in (path, real)
    ) or _MAINTENANCE.search(name):
        return None
    return Target(name, str(real), 'app', (real.stem,), (*identity, info.st_size, info.st_mtime_ns))


def catalog_target(row: dict) -> Target | None:
    name, package, raw = row.get('name'), row.get('package'), row.get('path')
    if not isinstance(name, str) or not clean(name):
        return None
    if isinstance(package, str):
        if (_PACKAGE.fullmatch(package) and not _MAINTENANCE.search(name)
                and package.split('_')[0].split('.')[-1].casefold() not in _HOSTS):
            return Target(name, package, 'package')
        return None
    if not isinstance(raw, str) or not clean(raw):
        return None
    path = Path(raw)
    return file_target(name, path, folder=path.suffix.lower() != '.exe')


def _environment() -> dict[str, str]:
    # Avoid passing the backend's credentials, Python configuration or Electron flags to apps.
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(('CASTORICE_', 'DASHSCOPE_', 'PYTHON', '_PYI_', 'PYINSTALLER_',
                                         'ELECTRON_', 'QT_', 'QTWEBENGINE_', 'QML_', 'MODEL_BEST', 'MODELBEST_'))
           and k.upper() not in {'QML2_IMPORT_PATH', 'ICU_DATA', 'NODE_OPTIONS', 'NODE_PATH', '_MEIPASS2',
                                  'SSL_CERT_FILE', 'REQUESTS_CA_BUNDLE'}
           and not k.upper().endswith(('_API_KEY', '_TOKEN', '_SECRET', '_PASSWORD'))}
    bundle = getattr(sys, '_MEIPASS', None)
    if bundle:
        base = os.path.normcase(os.path.abspath(bundle))
        def external(entry):
            path = os.path.normcase(os.path.abspath(entry.strip().strip('"')))
            return path != base and not path.startswith(base + os.sep)
        for name in env:
            if name.upper() == 'PATH':
                env[name] = os.pathsep.join(p for p in env[name].split(os.pathsep) if p and external(p))
    return env


def installed_apps() -> list[Target]:
    if os.name != 'nt':
        raise OSError('Windows is required')
    powershell = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    result = subprocess.run([str(powershell), '-NoLogo', '-NoProfile', '-NonInteractive', '-Command', _INVENTORY],
                            shell=False, creationflags=subprocess.CREATE_NO_WINDOW, timeout=18, check=True,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=_environment())
    rows = json.loads(result.stdout.decode('utf-8-sig'))
    return [target for row in rows if isinstance(row, dict) and (target := catalog_target(row))]


def folder_entries(granted: tuple[str, ...]) -> list[Target]:
    """Only the immediate desktop entries, common locations and granted roots. No file contents."""
    found: list[Target] = []
    aliases = {'desktop': ('桌面', 'Desktop'), 'documents': ('文档', '我的文档', 'Documents'),
               'downloads': ('下载', 'Downloads')}
    roots = list(known_folders())
    if os.name == 'nt' and (shared := _known_folder('C4AA340D-F20F-4863-AFEF-F87EF2E6BA25')):
        roots.append(('public', shared))
    roots.extend(('granted', Path(value)) for value in granted if value)
    for key, root in roots:
        target = file_target(root.name, root, folder=True, aliases=aliases.get(key, ()))
        if target is None:
            continue
        if key != 'public':
            found.append(target)
        if key in ('desktop', 'public'):
            try:
                for entry in root.iterdir():
                    if entry.is_symlink() or entry.is_junction():
                        continue
                    if child := file_target(entry.name, entry, folder=True):
                        found.append(child)
            except OSError:
                continue
    return found


async def launch(target: Target, *, guard) -> dict | None:
    """Dispatch one approved identifier. Never run a shell, command line or shortcut supplied by a model."""
    if os.name != 'nt':
        raise OSError('Windows is required')
    if target.kind == 'package':
        if not _PACKAGE.fullmatch(target.location):
            raise ValueError('Invalid package')
        executable = Path(os.environ['SystemRoot']) / 'explorer.exe'
        command = [str(executable), 'shell:AppsFolder\\' + target.location]
    elif target.kind == 'folder':
        os.startfile(target.location, 'explore')
        return None
    else:
        from .windows_launch import start_application
        return await start_application(target, guard)
    subprocess.Popen(command, cwd=str(Path(command[0]).parent), shell=False, env=_environment(),
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
