"""Ship two complete Windows applications from a single clean PyInstaller staging tree."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'desktop'), str(ROOT / 'castorice_backend')]
try:
    from hub_entry import VERSION
    from agent.team import ACTORS
    from agent.team_profiles import MAX_GIF, verify_gif
finally:
    del sys.path[:2]

BUILD = ROOT / 'desktop-build'
EDITION_NAMES = {'Lite': '精简版', 'Full': '完整版'}


def payload(stage):
    files = {}
    for name in ('CastoriceHub.exe', '_internal', 'web/index.html', 'web/assets', 'web/pdfjs'):
        item = stage / name
        if not item.exists():
            raise FileNotFoundError(item)
        for source in sorted(item.rglob('*')) if item.is_dir() else [item]:
            if not source.is_file():
                continue
            relative = source.relative_to(stage).as_posix()
            if (source.is_symlink() or not source.resolve().is_relative_to(stage.resolve())
                    or source.name.lower() in {'.env', 'settings.json', 'castorice.db', 'hub-session.json'}
                    or source.name.lower().startswith('.env.')):
                raise ValueError(f'Unexpected file in staging area: {relative}')
            files[relative] = source
    return files


def portraits(source):
    result = {}
    for name in ACTORS.values():
        path = source / (name + '.gif')
        if not path.is_file():
            raise FileNotFoundError(path)
        if path.is_symlink() or path.stat().st_size > MAX_GIF:
            raise ValueError(f'Invalid portrait: {name}')
        data = path.read_bytes()
        verify_gif(data)
        result['team/' + path.name] = data
    return result


def guide(edition):
    note = ('已内置全部七张团队 GIF，无需另行导入。' if edition == 'Full'
            else '默认显示角色首字母。仍可在「应用设置 → Agent 团队」中添加自己的 GIF。')
    return f"""Castorice Hub {VERSION} · {EDITION_NAMES[edition]} · Windows x64

本包可独立运行，两个版本只选一个。{note}
请完整解压到新目录，不要只取出 EXE，也不要覆盖另一个版本。
双击 CastoriceHub.exe 启动后台，在浏览器打开 http://127.0.0.1:18573/ 进入中枢。
在「应用设置 → 模型与功能」选择推理模式，云端需要自备密钥，本地推理需要 Ollama。
本包不含模型权重或额外 MCP 服务。精简版和完整版的工具与多 Agent 能力相同。

在解压目录打开 PowerShell，可使用以下命令
.\\CastoriceHub.exe open     启动中枢并打开网页
.\\CastoriceHub.exe status   查看运行版本
.\\CastoriceHub.exe stop     停止后台

两个版本共用本机数据和配对信息。切换版本前先结束任务，并停止原中枢。
如果桌面应用占用端口，请先从托盘退出。自定义头像优先于内置头像。
这是独立中枢服务。请勿在 Studio 的插件管理器中导入此 ZIP。
""".replace('\n', '\r\n').encode('utf-8-sig')


def package(dest, files, edition, art):
    if edition == 'Full' and len(art) != len(ACTORS):
        raise ValueError('Full requires every portrait')
    folder = f'CastoriceHub-{edition}'
    archive = dest / f'CastoriceHub-{VERSION}-{edition}-win-x64.zip'
    with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED) as z:
        digests = {}
        for name, src in files.items():
            z.write(src, f'{folder}/{name}')
            with src.open('rb') as f:
                digests[name] = hashlib.file_digest(f, 'sha256').hexdigest()
        instructions = guide(edition)
        z.writestr(f'{folder}/使用说明.txt', instructions)
        digests['使用说明.txt'] = hashlib.sha256(instructions).hexdigest()
        if edition == 'Full':
            for name, data in art.items():
                z.writestr(f'{folder}/{name}', data, compress_type=zipfile.ZIP_STORED)
                digests[name] = hashlib.sha256(data).hexdigest()
        z.writestr(f'{folder}/hub.json', json.dumps(dict(
            service='castorice-agent', version=VERSION, edition=edition.lower(),
            platform='windows-x64', entrypoint='CastoriceHub.exe', kind='standalone',
            package_schema=1, protocol_min=1, protocol_max=1, lifecycle=1, files=digests,
            bundled_avatars=len(art) if edition == 'Full' else 0), indent=2))
    return archive


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--edition', default='Auto', choices=('Auto', 'Lite', 'Full', 'Both'))
    args = parser.parse_args()
    files = payload(BUILD / 'CastoriceHub')
    art = {}
    if args.edition != 'Lite':
        try:
            art = portraits(ROOT / 'castorice_vue/public/avatars/team')
        except FileNotFoundError:
            if args.edition != 'Auto':
                raise
            print('Team GIFs missing. Creating Lite only.')
    variants = (['Lite', 'Full'] if art else ['Lite']) if args.edition == 'Auto' else (
        ['Lite', 'Full'] if args.edition == 'Both' else [args.edition])
    out = BUILD / 'releases' / VERSION
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        archives = [package(Path(tmp), files, edition, art) for edition in variants]
        for archive in archives:
            target = archive.replace(out / archive.name)
            print(f'{target.name}  {target.stat().st_size} bytes')


if __name__ == '__main__':
    main()
