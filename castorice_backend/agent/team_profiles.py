"""Hub-owned display identities, optional GIF packages and authenticated local management."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import zipfile
import zlib

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response
from PIL import Image
from pydantic import BaseModel, ConfigDict

from .team import ACTORS, LEADER, actor_id

MAX_GIF = 24 * 1024**2
MAX_PACK = 128 * 1024**2
MANIFEST = 'team/manifest.json'
CACHE = {'Cache-Control': 'private, no-cache', 'X-Content-Type-Options': 'nosniff'}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def verify_gif(data):
    if len(data) > MAX_GIF or data[:6] not in (b'GIF87a', b'GIF89a'):
        raise ValueError('gif')
    with Image.open(io.BytesIO(data), formats=['GIF']) as image:
        if max(image.size) > 2048 or image.width * image.height > 2_500_000:
            raise ValueError('dimensions')
        image.load()
        # Bound frame scanning even for a file containing many tiny frames.
        try:
            image.seek(2000)
        except EOFError:
            return
        raise ValueError('frames')


def write_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        name = Path(temp.name)
        temp.write(data)
    try:
        name.replace(path)
    finally:
        name.unlink(missing_ok=True)


def read_pack(data):
    """Read exact members only. Never extract archive paths into the filesystem."""
    expected = {f'team/{key}.gif' for key in ACTORS} | {MANIFEST}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        files = archive.infolist()
        if len(files) != len(expected) or set(archive.namelist()) != expected:
            raise ValueError('members')
        if (sum(f.file_size for f in files) > MAX_PACK or archive.getinfo(MANIFEST).file_size > 16384
                or any(f.file_size > MAX_GIF for f in files)):
            raise ValueError('size')
        info = json.loads(archive.read(MANIFEST))
        if info['version'] != 1 or set(info['avatars']) != set(ACTORS):
            raise ValueError('manifest')
        for key in ACTORS:
            gif = archive.read(f'team/{key}.gif')
            if sha(gif) != info['avatars'][key]:
                raise ValueError('digest')
            verify_gif(gif)
            yield key, gif


class Names(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    revision: str
    names: dict[str, str]


class Profiles:
    def __init__(self, data_dir=None, bundled=None):
        self.root = Path(data_dir) / 'team-profiles' if data_dir else None
        self.bundled = Path(bundled) if bundled else None
        self.lock = threading.RLock()
        self.cache = {}
        self.names, self.assets = {}, {}
        if self.root:
            try:
                saved = json.loads((self.root / 'profiles.json').read_text('utf-8'))
                self.names = self.validate(saved['names'])
                self.assets = {k:v for k,v in saved['avatars'].items()
                               if k in ACTORS and isinstance(v, str) and re.fullmatch('[0-9a-f]{64}', v)}
            except (OSError, ValueError, KeyError, AttributeError, TypeError):
                self.names, self.assets = {}, {}

    @staticmethod
    def default(data_dir):
        web = os.getenv('CASTORICE_WEB_DIR')
        root = Path(web) if web else Path(__file__).resolve().parents[2] / 'castorice_vue/public'
        # Keep the standalone hub's artwork outside the public static mount.
        if getattr(sys, 'frozen', False):
            # Windows TEMP may use a short path while the executable resolves to its long name.
            install = Path(sys.executable).resolve().parent
            if root.resolve() == install / 'web':
                return Profiles(data_dir, install / 'team')
        return Profiles(data_dir, root / 'avatars/team')

    @staticmethod
    def validate(names):
        if not isinstance(names, dict) or set(names) - ACTORS.keys():
            raise ValueError('unknown actor')
        clean = {}
        for key, original in ACTORS.items():
            name = names.get(key, original)
            if not isinstance(name, str) or not 1 <= len(name.strip()) <= 32 or not name.isprintable():
                raise ValueError('invalid name')
            clean[key] = name.strip()
        if len({v.casefold() for v in clean.values()}) != len(clean):
            raise ValueError('duplicate name')
        return clean

    def _asset(self, key):
        path = None
        expected = self.assets.get(key)
        if expected and self.root:
            path = self.root / (expected + '.gif')
        elif self.bundled:
            path = self.bundled / (ACTORS[key] + '.gif')
        if path is None:
            return None
        try:
            stat = path.stat()
            if not path.is_file() or path.is_symlink() or stat.st_size > MAX_GIF:
                return None
            stamp = (path, stat.st_mtime_ns, stat.st_size)
            if self.cache.get(key, (None,))[0] != stamp:
                data = path.read_bytes()
                # Imported blobs were decoded during installation. A matching digest pins the exact bytes.
                if not expected:
                    verify_gif(data)
                digest = sha(data)
                if expected and expected != digest:
                    return None
                self.cache[key] = stamp, digest
            return path, self.cache[key][1], stat.st_size
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            return None

    def catalog(self):
        with self.lock:
            cards = []
            for key, name in ACTORS.items():
                asset = self._asset(key)
                avatar = None
                if asset:
                    _, digest, size = asset
                    avatar = dict(path=f'team/avatars/{key}.gif?v={digest}', media_type='image/gif',
                                  sha256=digest, bytes=size)
                cards.append(dict(id=key, name=name, display_name=self.names.get(key, name),
                                  role='leader' if name == LEADER else 'worker', avatar=avatar))
            revision = sha(json.dumps(cards, ensure_ascii=False, sort_keys=True).encode())
            bundled = bool(self.bundled) and all((self.bundled / (name + '.gif')).is_file()
                                                 for name in ACTORS.values())
            return dict(version=1, revision=revision, leader_id=actor_id(LEADER), cards=cards,
                        bundled_avatars=bundled)

    def avatar(self, key, request, version):
        if key not in ACTORS:
            raise HTTPException(404, 'Unknown team member')
        with self.lock:
            asset = self._asset(key)
            if not asset or (version and version != asset[1]):
                raise HTTPException(404, 'Avatar unavailable or changed')
            path, digest, _ = asset
            headers = {**CACHE, 'ETag': '"' + digest + '"'}
            if headers['ETag'] == request.headers.get('if-none-match'):
                return Response(status_code=304, headers=headers)
            try:
                data = path.read_bytes()
            except OSError:
                raise HTTPException(404, 'Avatar unavailable') from None
            if sha(data) != digest:
                raise HTTPException(409, 'Refresh the team catalog')
            return Response(data, media_type='image/gif', headers=headers)

    def update(self, revision, *, names=None, pack=None, single=None):
        if not self.root:
            raise HTTPException(503, 'Team settings unavailable')
        with self.lock:
            if revision != self.catalog()['revision']:
                raise HTTPException(409, '团队配置已更新，请刷新后重试')
            new_names, avatars = self.names, dict(self.assets)
            if names is not None:
                try:
                    new_names = self.validate(names)
                except ValueError:
                    raise HTTPException(422, '显示名须唯一，长度为 1 到 32 个字符') from None
            if pack is not None or single:
                try:
                    if single:
                        key, payload = single
                        if key not in ACTORS:
                            raise ValueError('id')
                        if not payload:
                            avatars.pop(key, None)
                        else:
                            verify_gif(payload)
                            avatars[key] = sha(payload)
                            write_atomic(self.root / (avatars[key] + '.gif'), payload)
                    else:
                        # Validate the complete pack before switching any active identity.
                        verified = dict(read_pack(pack))
                        for key, payload in verified.items():
                            avatars[key] = sha(payload)
                            write_atomic(self.root / (avatars[key] + '.gif'), payload)
                except (ValueError, KeyError, IndexError, TypeError, SyntaxError, RuntimeError,
                        zipfile.BadZipFile, zlib.error, Image.DecompressionBombError, EOFError, OSError):
                    raise HTTPException(422, '无法导入，请检查 GIF 格式、资源包完整性及可用空间') from None
            write_atomic(self.root / 'profiles.json', json.dumps(dict(names=new_names, avatars=avatars),
                                                                ensure_ascii=False).encode())
            self.names, self.assets = new_names, avatars
            return self.catalog()


async def read_limited(request, limit):
    data = bytearray()
    async for part in request.stream():
        if len(data) + len(part) > limit:
            raise HTTPException(413, '团队头像文件超过大小限制')
        data.extend(part)
    if not data:
        raise HTTPException(422, '请选择文件')
    return bytes(data)


def mount_profiles(router, store, settings_page, authorize):
    import asyncio

    @router.get('/api/settings/team')
    async def preferences(request: Request):
        settings_page(request)
        return JSONResponse(await asyncio.to_thread(store.catalog), headers={'Cache-Control':'no-store'})

    @router.put('/api/settings/team')
    async def rename(request: Request):
        from .md_protocol import read_body
        settings_page(request)
        body = await read_body(request, Names)
        return await asyncio.to_thread(store.update, body.revision, names=body.names)

    @router.post('/api/settings/team/pack')
    async def install(request: Request, revision: str):
        settings_page(request)
        data = await read_limited(request, MAX_PACK)
        return await asyncio.to_thread(store.update, revision, pack=data)

    @router.post('/api/settings/team/avatars/{key}')
    @router.delete('/api/settings/team/avatars/{key}')
    async def edit_avatar(key: str, request: Request, revision: str):
        settings_page(request)
        data = b'' if request.method == 'DELETE' else await read_limited(request, MAX_GIF)
        return await asyncio.to_thread(store.update, revision, single=(key, data))

    @router.get('/api/v1/host/team')
    @router.get('/api/v1/md/team')
    async def discover(request: Request):
        authorize(request)
        result = await asyncio.to_thread(store.catalog)
        authorize(request)
        headers = {**CACHE, 'ETag': '"' + result['revision'] + '"', 'Vary': 'Authorization'}
        if request.headers.get('if-none-match') == headers['ETag']:
            return Response(status_code=304, headers=headers)
        return JSONResponse(result, headers=headers)

    @router.get('/api/v1/host/team/avatars/{key}.gif')
    @router.get('/api/v1/md/team/avatars/{key}.gif')
    async def avatar(key: str, request: Request, v: str = ''):
        authorize(request)
        result = await asyncio.to_thread(store.avatar, key, request, v)
        authorize(request)
        result.headers['Vary'] = 'Authorization'
        return result
