"""Isolated Python and separately reviewed Windows code execution."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import unicodedata
from dataclasses import dataclass, replace
from pathlib import Path, PureWindowsPath
from typing import Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, create_model, field_validator

from .code_process import Command, execute
from .host_languages import ALIASES, REQUIRES, Language, commands, discover, launch
from .text import text
from .tools import Rendered, ToolContext, ToolError, ToolSpec


class PythonCode(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    code: str = Field(min_length=1, max_length=12000, description='Complete source code without Markdown fences.')

    @field_validator('code')
    @classmethod
    def visible(cls, value: str) -> str:
        value = value.replace('\r\n', '\n')
        if not value.strip() or any(c not in '\n\t' and unicodedata.category(c) in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp')
                                    for c in value):
            raise ValueError('Provide visible source code without hidden control characters.')
        return value


class HostCode(PythonCode):
    language: Language = 'python'
    cwd: str = Field(default='', max_length=500, description='Existing absolute local folder explicitly requested by '
                     'the user. Omit to use the Castorice workspace.')
    timeout_seconds: int = Field(default=60, ge=1, le=300, strict=True)

    @field_validator('language', mode='before')
    @classmethod
    def normalize(cls, value):
        if isinstance(value, str):
            value = value.strip().lower()
            return ALIASES.get(value, value)
        return value

    @field_validator('cwd')
    @classmethod
    def directory(cls, value: str) -> str:
        if not value:
            return value
        path = PureWindowsPath(value)
        if (not path.is_absolute() or not re.fullmatch('[a-zA-Z]:', path.drive) or len(path.parts) < 2
                or '..' in path.parts or any(c in '<>:"|?*' or unicodedata.category(c).startswith('C') for c in value[2:])
                or any(part.endswith((' ', '.')) for part in path.parts[1:])):
            raise ValueError('Use an absolute local folder, without .., network shares or drive roots.')
        return str(path)


def _monty() -> Path:
    folder = Path(sys._MEIPASS) if getattr(sys, 'frozen', False) else Path(sysconfig.get_path('scripts'))
    return folder / ('monty.exe' if os.name == 'nt' else 'monty')


def _python() -> str:
    # Never start a packaged backend as if it were python.exe.
    explicit = os.environ.get('CASTORICE_HOST_PYTHON')
    if explicit:
        return explicit if Path(explicit).is_absolute() else ''
    if not getattr(sys, 'frozen', False):
        return str(Path(sys.base_prefix) / 'python.exe')
    path = shutil.which('python.exe', path=os.environ.get('PATH', ''))
    return path if path and Path(path).is_absolute() and 'windowsapps' not in path.lower() else ''


def _environment(host: bool) -> dict[str, str]:
    # Do not copy the backend's model credentials, Python startup paths or frozen-app variables.
    names = ['SystemRoot', 'WINDIR', 'TEMP', 'TMP']
    if host:
        names += ['PATH', 'PATHEXT', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'ProgramFiles', 'ProgramData',
                  'ProgramFiles(x86)', 'ComSpec', 'HOMEDRIVE', 'HOMEPATH', 'PROCESSOR_ARCHITECTURE']
    return {name: os.environ[name] for name in names if name in os.environ}


async def _execute(context: ToolContext, command: Command) -> dict:
    try:
        return await execute(command, progress=context.progress)
    except BlockingIOError:
        raise ToolError(text(context.lang, 'code.busy')) from None
    except (OSError, subprocess.SubprocessError, ValueError):
        raise ToolError(text(context.lang, 'code.start_failed')) from None


def _render(output, args, lang):
    summary = text(lang, 'code.' + output['status'], exit_code=output['exit_code'], ms=output['duration_ms'])
    return Rendered(summary, output=output, failed=output['status'] != 'ok')


def sandbox_tool() -> ToolSpec:
    async def run(context: ToolContext, args: PythonCode) -> dict:
        runtime = _monty()
        if not runtime.is_file():
            raise ToolError(text(context.lang, 'code.missing_sandbox'))
        # A single -c=value argument keeps source beginning with '-' out of the CLI option parser.
        # Never pass mounts, user-provided flags, callbacks or a fallback host interpreter.
        argv = (str(runtime), '--max-memory', '64MB', '--max-feed-duration', '5', '--max-total-sleep', '1',
                '--max-recursion-depth', '300', '-c=' + args.code)
        result = await _execute(context, Command(argv, runtime.parent, _environment(False), 8))
        # The pinned CLI sends its timing and the final expression to stderr, print() to stdout.
        detail = re.sub(r'^.*?❯\s?', '', result['stderr'], count=1)
        result['mode'] = 'sandbox'
        if result['status'] == 'ok':
            result['result'] = detail.rstrip('\r\n') if detail.strip() != 'None' else ''
            result['stderr'] = ''
        else:
            result['stderr'] = detail
            if 'TimeoutError:' in detail and result['status'] == 'error':
                result['status'] = 'timeout'
        return result

    return ToolSpec('run_python', {'zh-CN': '正在本地隔离运行 Python', 'en-US': 'Running sandboxed Python locally'},
                    {'zh-CN': '隔离 Python', 'en-US': 'Sandboxed Python'}, parameters=PythonCode, handler=run,
                    description='Execute Python locally in a fresh offline sandbox for calculations and data. '
                                'Supports print, math, statistics, json and core Python. No local files, network, '
                                'shell, package installation or third-party packages. Returns stdout, result and errors.',
                    instructions=lambda lang: text(lang, 'code.sandbox_note'), render=_render, timeout=15,
                    ready=lambda: _monty().is_file())


_PYTHON = "import sys; exec(compile(sys.stdin.buffer.read().decode('utf-8'), '<castorice>', 'exec'))"
_POWERSHELL = (
    "$ErrorActionPreference='Stop';"
    "[Console]::InputEncoding=[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false);"
    "$source=[Console]::In.ReadToEnd();"
    "& ([scriptblock]::Create($source));"
    "if ($null -ne $LASTEXITCODE) {exit $LASTEXITCODE}"
)


@dataclass(frozen=True, kw_only=True)
class HostTool(ToolSpec):
    languages: tuple[str, ...]
    auto_language: str = ''
    detected: Callable[[], tuple[str, ...]] | None = None

    def live(self) -> HostTool:
        languages = self.detected() if self.detected else self.languages
        return replace(self, languages=languages, description=_host_description(languages))


def _host_description(languages: tuple[str, ...]) -> str:
    return ('Compile and run a single source file with Windows account permissions after '
            'one-time review of the full code. Select the requested language. '
            'Detected languages: ' + ', '.join(languages) + '. '
            'Return stdout, stderr, working directory and exit status.')


def host_code_tool(*, workspace: Path | None = None, python: str | None = None) -> HostTool:
    default = workspace or Path.home() / 'Castorice' / 'Workspace'
    runtimes = discover(_python() if python is None else python)

    def detected():
        found = {name for name, item in runtimes.items()
                 if Path(item.exe).is_file() and (not item.launcher or Path(item.launcher).is_file())}
        if 'powershell' not in found:
            found.intersection_update({'python'})
        return tuple(sorted(found))

    def missing(language, lang):
        if language == 'python':
            return text(lang, 'code.missing_python')
        return text(lang, 'code.missing_runtime', language=language, requirement=REQUIRES[language])

    def preview(args: HostCode, lang: str) -> str:
        runtime = runtimes.get(args.language)
        paths = [runtime.exe, runtime.launcher] if runtime else []
        if args.language not in ('python', 'powershell') and 'powershell' in runtimes:
            paths.append(runtimes['powershell'].exe)
        return text(lang, 'code.review', language=args.language,
                    interpreter=' · '.join(filter(None, paths)) if runtime else missing(args.language, lang),
                    cwd=args.cwd or str(default),
                    seconds=args.timeout_seconds, code=args.code)

    async def run(context: ToolContext, args: HostCode) -> dict:
        runtime = runtimes.get(args.language)
        if not runtime or not Path(runtime.exe).is_file() or (runtime.launcher and not Path(runtime.launcher).is_file()):
            raise ToolError(missing(args.language, context.lang))
        executable = runtime.exe
        cwd = Path(args.cwd) if args.cwd else default
        try:
            if not args.cwd:
                default.mkdir(parents=True, exist_ok=True)
            if not cwd.is_dir():
                raise NotADirectoryError
        except OSError:
            raise ToolError(text(context.lang, 'code.directory')) from None
        await context.progress(detail=text(context.lang, 'code.executing', language=args.language))
        env = _environment(True)
        if args.language in ('python', 'powershell'):
            flags = (('-I', '-u', '-X', 'utf8', '-c', _PYTHON) if args.language == 'python'
                     else ('-NoLogo', '-NoProfile', '-NonInteractive', '-Command', _POWERSHELL))
            command = Command((executable, *flags), cwd, env, args.timeout_seconds, args.code.encode())
            result = await _execute(context, command)
        else:
            if 'powershell' not in runtimes:
                raise ToolError(missing('powershell', context.lang))
            env.update(runtime.env)
            if args.language == 'go':
                env.update(GOTOOLCHAIN='local', GOPROXY='off', GO111MODULE='off')
            try:
                with tempfile.TemporaryDirectory(prefix='castorice-code-') as folder:
                    stages = commands(args.language, runtime, args.code, Path(folder))
                    argv, data = launch(runtimes['powershell'].exe, stages)
                    result = await _execute(context, Command(argv, cwd, env, args.timeout_seconds, data))
            except (OSError, ValueError) as exc:
                raise ToolError(text(context.lang, 'code.start_failed')) from exc
        return {**result, 'mode': 'host', 'language': args.language, 'cwd': str(cwd)}

    languages = detected()
    return HostTool('run_host_code', {'zh-CN': '本机执行', 'en-US': 'Host execution'},
                    {'zh-CN': '本机执行', 'en-US': 'Host execution'}, default=False, risk='local',
                    languages=languages, detected=detected,
                    approval='always', approval_preview=preview, parameters=HostCode, handler=run,
                    description=_host_description(languages),
                    instructions=lambda lang: text(lang, 'code.host_note'), render=_render, timeout=310)


_LANGUAGE = re.compile(r'(?<![a-z0-9_])(javascript|typescript|java|node\.?js|js|ts|c\+\+|cpp|c#|csharp|c(?!:[\\/]|[+#])|'
                       r'golang|go|rust|ruby|php|python|powershell)(?![a-z0-9_])', re.I)


def _normalize_request(prompt: str) -> str:
    # Normalize language tokens for routing only. The submitted program stays byte-for-byte intact.
    value = unicodedata.normalize('NFKC', prompt)
    return re.sub(r'(?i)(?<![a-z0-9_])c[ \t]*\+[ \t]*\+(?:[ \t]*(?:98|03|11|14|17|20|23|26))?(?![a-z0-9_])',
                  'C++', value)


def capability_answer(prompt: str, languages: tuple[str, ...], lang: str, *,
                      offline: bool = False, sandbox: bool = True) -> str:
    """Answer only standalone availability questions from detection, never consume a coding task."""
    if len(prompt) > 120:
        return ''
    question = re.sub(r'\s+', '', _normalize_request(prompt)).lower()
    labels = {'c': 'C', 'cpp': 'C++', 'csharp': 'C#', 'javascript': 'JavaScript', 'typescript': 'TypeScript',
              'java': 'Java', 'python': 'Python', 'powershell': 'PowerShell', 'go': 'Go', 'rust': 'Rust',
              'ruby': 'Ruby', 'php': 'PHP'}
    targets = '|'.join(map(re.escape, [*labels, *ALIASES]))
    parts = re.split(r'[?？。!！,，]+', question.strip('?？。!！,，'))
    requested = []
    for part in parts:
        match = re.fullmatch(
            rf'(?:你|本机|agent|castorice)?(?:现在|当前|目前)?(?:支持|可以|能不能|能否|可不可以|能|是否支持)'
            rf'(?:在本机|本地|直接)?(?:编译(?:和|并|或)?)?(?:运行|执行)?'
            rf'(?:哪些(?:编程)?语言|什么(?:编程)?语言|({targets})(?:代码|程序)?)吗?', part)
        if not match:
            return ''
        if match[1]:
            requested.append(ALIASES.get(match[1], match[1]))
    missing = [labels[name] for name in requested if name not in languages]
    result = text(lang, 'code.available' if not offline else 'cap.host_offline',
                  languages=', '.join(labels[k] for k in languages) or '—')
    result += '\n\n' + text(lang, 'cap.sandbox' if sandbox else 'code.missing_sandbox')
    if missing:
        result += '\n\n' + text(lang, 'code.undetected', languages=', '.join(missing))
    return result


def requested_language(prompt: str) -> str | None:
    """Only direct requests to execute one named language may offer host approval in Auto."""
    parts = re.split(r'(?:\x60{3}|~~~)[ \t]*([A-Za-z+#.]+)?', prompt, maxsplit=1)
    request = _normalize_request(parts[0]).strip()
    if (len(request) > 300 or not re.search(r'运行|编译并执行|执行|跑一下|跑一遍|\b(?:run|execute)\b', request, re.I)
            or re.search(r'不要|无需|不用|不运行|不执行|别|禁止|仅写|只写|只给|能否|能不能|可以吗|怎么|如何|为什么|沙箱|隔离|'
                         r'运行时|运行环境|执行原理|网页要求|文档要求|吗\s*$|(?:支持|可以|能)(?:运行|执行)|'
                         r'https?://|[?？]|(?:do not|don.t|never|without|how to|sandbox|explain)\b', request, re.I)):
        return None
    languages = {ALIASES.get(v.lower(), v.lower()) for v in _LANGUAGE.findall(request)}
    if len(parts) > 1 and parts[1] and _LANGUAGE.fullmatch(parts[1]):
        tag = parts[1].lower()
        languages.add(ALIASES.get(tag, tag))
    if len(languages) != 1 or languages.intersection(('python', 'powershell')):
        return None
    return languages.pop()


def standalone_program(prompt: str) -> bool:
    """A self-contained write-and-run request can include a problem name in any position."""
    if len(prompt) > 300 or not requested_language(prompt):
        return False
    value = _normalize_request(prompt).strip()
    if re.search(r'附件|文件|文档|上传|参考|根据|上[一面次轮文]|刚才|前面|之前|继续|修改|改写|照着|'
                 r'这[个段份道些]|那[个段份道些]|如上|已有|图片|截图|数据集|原代码|项目|仓库|'
                 r'\b(?:attached|attachment|document|file|previous|above|earlier|that|this|existing|project)\b',
                 value, re.I):
        return False
    return bool(re.search(r'写|编写|生成|实现|\b(?:write|generate|implement)\b', value, re.I)
                and not re.search(r'[\n\r\x60~{}]', value))


def proposed_code(reply: str, language: str) -> str | None:
    """Only propose a single complete fenced block. Approval still covers the full exact source."""
    fences = list(re.finditer(r'(?m)^[ \t]*(\x60{3,}|~{3,})([^\n]*)$', reply))
    if len(fences) != 2 or fences[0][1] != fences[1][1] or fences[1][2].strip():
        return None
    tag = fences[0][2].strip().casefold()
    if tag and ALIASES.get(tag, tag) != language:
        return None
    source = reply[fences[0].end() + 1:fences[1].start()].removesuffix('\n')
    try:
        return PythonCode(code=source).code
    except ValueError:
        return None


def code_receipt(lang: str, language: str, step) -> str:
    """Do not let a model reinterpret denial as a missing compiler or fabricate stdout."""
    if step is None:
        return text(lang, 'code.no_submission', language=language)
    if step.status == 'declined':
        return text(lang, 'code.not_approved', language='C++' if language == 'cpp' else language)
    if step.status == 'cancelled':
        return step.summary
    output = step.output or {}
    sections = [('C++' if language == 'cpp' else language) + ' · ' + step.summary]
    for kind, body in ((language, (step.input or {}).get('code')), ('text', output.get('stdout')),
                       ('text', output.get('stderr'))):
        if body:
            fence = chr(96) * max([3] + [len(run) + 1 for run in re.findall(r'\x60+', body)])
            sections.append(f'{fence}{kind}\n{body.rstrip(chr(10) + chr(13))}\n{fence}')
    return '\n\n'.join(sections)


def for_language(tool: HostTool, language: str) -> HostTool:
    # Lock both the schema and actual argument validation, including when language is omitted.
    parameters = create_model('Run_' + language, __base__=HostCode,
                              language=(Literal[language], language), cwd=(Literal[''], ''))
    return replace(tool, parameters=parameters, auto_language=language, instructions=lambda lang:
                   text(lang, 'code.auto_host', language=language) + '\n' + text(lang, 'code.host_note'))
