"""Discover local Windows toolchains and build fixed, single-file compile/run commands."""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

Language = Literal['python', 'powershell', 'java', 'javascript', 'typescript', 'c', 'cpp', 'csharp',
                   'go', 'rust', 'ruby', 'php']
ALIASES = {'c++': 'cpp', 'c#': 'csharp', 'js': 'javascript', 'ts': 'typescript', 'golang': 'go',
           'node.js': 'javascript', 'nodejs': 'javascript', 'rs': 'rust', 'rb': 'ruby'}
REQUIRES = {'java': 'JDK (javac + java)', 'javascript': 'Node.js', 'typescript': 'Node.js 22.18+',
            'c': 'GCC / MSVC + Windows SDK', 'cpp': 'G++ / MSVC + Windows SDK',
            'csharp': 'Roslyn / .NET Framework (csc)', 'go': 'Go', 'rust': 'Rust (rustc)',
            'php': 'PHP CLI', 'ruby': 'Ruby', 'powershell': 'Windows PowerShell'}


@dataclass(frozen=True)
class Runtime:
    exe: str
    launcher: str = ''
    env: dict[str, str] = field(default_factory=dict)


def _exe(name: str) -> str:
    # Search absolute local PATH entries only, never the current or requested working directory.
    for entry in os.get_exec_path():
        path = Path(entry.strip('"'))
        if not path.is_absolute() or len(path.drive) != 2 or 'windowsapps' in str(path).lower():
            continue
        candidate = path / (name + '.exe')
        if candidate.is_file():
            return str(candidate)
    return ''


def _visual_studio() -> Path | None:
    locator = Path(os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)')) / 'Microsoft Visual Studio/Installer/vswhere.exe'
    if os.name != 'nt' or not locator.is_file():
        return None
    try:
        root = subprocess.check_output(
            [str(locator), '-latest', '-products', '*', '-requires', 'Microsoft.VisualStudio.Component.VC.Tools.x86.x64',
             '-property', 'installationPath', '-utf8'], timeout=4, encoding='utf-8',
            creationflags=subprocess.CREATE_NO_WINDOW, stderr=subprocess.DEVNULL).strip()
        return Path(root) if Path(root).is_absolute() else None
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None


def _msvc(root: Path) -> Runtime | None:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Microsoft\Windows Kits\Installed Roots',
                            0, winreg.KEY_READ | winreg.KEY_WOW64_32KEY) as key:
            kit = Path(winreg.QueryValueEx(key, 'KitsRoot10')[0])
        def versions(parent):
            return sorted((p for p in parent.iterdir() if re.fullmatch(r'\d+(?:\.\d+)+', p.name)),
                          key=lambda p: tuple(map(int, p.name.split('.'))), reverse=True)
        vc = next(p for p in versions(root / 'VC/Tools/MSVC') if (p / 'bin/Hostx64/x64/cl.exe').is_file())
        sdk = next(p for p in versions(kit / 'Lib') if (p / 'um/x64/kernel32.lib').is_file())
        inc = kit / 'Include' / sdk.name
        env = {'INCLUDE': os.pathsep.join(map(str, [vc / 'include', inc / 'ucrt', inc / 'shared', inc / 'um'])),
               'LIB': os.pathsep.join(map(str, [vc / 'lib/x64', sdk / 'ucrt/x64', sdk / 'um/x64']))}
        return Runtime(str(vc / 'bin/Hostx64/x64/cl.exe'), env=env)
    except (OSError, StopIteration):
        return None


def discover(python: str) -> dict[str, Runtime]:
    windows = Path(os.environ.get('SystemRoot', r'C:\Windows'))
    paths = {'python': python, 'powershell': str(windows / 'System32/WindowsPowerShell/v1.0/powershell.exe'),
             'javascript': _exe('node'), 'c': _exe('gcc'), 'cpp': _exe('g++'), 'go': _exe('go'),
             'rust': _exe('rustc'), 'ruby': _exe('ruby'), 'php': _exe('php')}
    paths['typescript'] = paths['javascript']
    studio = _visual_studio()
    roslyn = studio / 'MSBuild/Current/Bin/Roslyn/csc.exe' if studio else None
    paths['csharp'] = str(roslyn if roslyn and roslyn.is_file() else windows / 'Microsoft.NET/Framework64/v4.0.30319/csc.exe')
    found = {name: Runtime(path) for name, path in paths.items() if path and Path(path).is_file()}
    if studio and (compiler := _msvc(studio)):
        for language in ('c', 'cpp'):
            found.setdefault(language, compiler)
    home = Path(os.environ.get('JAVA_HOME', ''))
    javac = home / 'bin/javac.exe'
    if not home.is_absolute() or not javac.is_file():
        javac = Path(_exe('javac'))
    java = javac.with_name('java.exe') if javac.name else None
    if java and java.is_file():
        found['java'] = Runtime(str(javac), str(java))
    return found


def _java_names(source: str) -> tuple[str, str]:
    # Keep file names separate from user-provided paths. Support package declarations.
    stripped = re.sub(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"', ' ', source, flags=re.S)
    identifier = r'(?:[^\W\d]|\$)[\w$]*'
    package = re.search(rf'\bpackage\s+({identifier}(?:\.{identifier})*)\s*;', stripped)
    declaration = rf'(?:class|record|interface|enum)\s+({identifier})'
    public = re.search(rf'\bpublic\s+(?:(?:final|abstract|strictfp|sealed)\s+)*{declaration}', stripped)
    first = public or re.search(rf'\b{declaration}', stripped)
    name = first[1] if first else 'Main'
    if len(name) > 128 or re.fullmatch(r'con|prn|aux|nul|com\d|lpt\d', name, re.I):
        raise ValueError('Invalid Java class name')
    return name + '.java', (package[1] + '.' if package else '') + name


def commands(language: str, runtime: Runtime, code: str, folder: Path) -> list[list[str]]:
    exe = runtime.exe
    output = str(folder / 'program.exe')
    if language == 'java':
        filename, main = _java_names(code)
        source = folder / filename
        source.write_text(code, encoding='utf-8')
        return [[exe, '-encoding', 'UTF-8', '-proc:none', '-classpath', str(folder), '-d', str(folder), str(source)],
                [runtime.launcher, '-Dfile.encoding=UTF-8', '-Dstdout.encoding=UTF-8', '-Dstderr.encoding=UTF-8',
                 '-cp', str(folder), main]]
    suffix = {'javascript': 'js', 'typescript': 'mts', 'c': 'c', 'cpp': 'cpp', 'csharp': 'cs',
              'go': 'go', 'rust': 'rs', 'ruby': 'rb', 'php': 'php'}[language]
    source = folder / ('main.' + suffix)
    source.write_text(code, encoding='utf-8')
    if language in ('c', 'cpp'):
        if Path(exe).name.lower() == 'cl.exe':
            flags = ['/nologo', '/utf-8', '/std:c++17' if language == 'cpp' else '/std:c17',
                     '/Fo' + str(folder / 'main.obj'), '/Fe' + output]
            if language == 'cpp':
                flags.append('/EHsc')
            return [[exe, *flags, str(source)], [output]]
        return [[exe, '-std=c++17' if language == 'cpp' else '-std=c17', str(source), '-o', output], [output]]
    if language == 'csharp':
        return [[exe, '/nologo', '/utf8output', '/codepage:65001', '/out:' + output, str(source)], [output]]
    if language == 'go':
        return [[exe, 'build', '-o', output, str(source)], [output]]
    if language == 'rust':
        return [[exe, '--edition=2021', str(source), '-o', output], [output]]
    return [[exe, str(source)]]


# The supervisor sends argv data only after assigning the parent to its Windows job.
# Never interpolate source, paths or arguments into PowerShell code.
_GATE = (
    "$ErrorActionPreference='Stop';"
    "[Console]::InputEncoding=[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false);"
    "$plan=ConvertFrom-Json -InputObject ([Console]::In.ReadToEnd());"
    "foreach ($stage in $plan.stages) {"
    "$program=$stage.program; $arguments=@($stage.arguments);"
    "& $program @arguments; if ($LASTEXITCODE -ne 0) {exit $LASTEXITCODE}}"
)


def launch(powershell: str, stages: list[list[str]]) -> tuple[tuple[str, ...], bytes]:
    plan = {'stages': [{'program': exe, 'arguments': args} for exe, *args in stages]}
    return ((powershell, '-NoLogo', '-NoProfile', '-NonInteractive', '-Command', _GATE),
            json.dumps(plan, ensure_ascii=False).encode('utf-8'))
