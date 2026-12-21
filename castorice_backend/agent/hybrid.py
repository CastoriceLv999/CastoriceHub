"""Local-only capability probes and per-turn model selection. No inference or model download during discovery."""
from __future__ import annotations

import asyncio
import os
import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx
from fastapi import HTTPException

from providers import modelbest
from . import planning

MIB = 1024 ** 2
CACHE_SECONDS = 15
PRIVATE = re.compile(r'(?:不要|禁止|不许|不能|不得)(?:上传|联网|外发|上云|使用云端|发送到云端)|仅(?:在)?(?:本机|本地|离线)|'
                     r'只用(?:本机|本地)|不出本机|本地模型处理|local only|offline only|do not (?:upload|send)', re.I)
LOCAL_DATA = re.compile(r'发票|本机|本地|文件夹|桌面|隐私|财务|病历|个人资料|[a-z]:[\\/]|invoice|private|local file', re.I)
TOOL_TASK = re.compile(r'打开|启动|退出|关闭|读取|检索|搜索|联网|运行|执行|显示器|分辨率|文件|浏览器|MCP|'
                       r'\b(?:run|launch|search|open|browse|read|display|execute|close)\b', re.I)


@dataclass(frozen=True)
class Device:
    cores: int
    available_mb: int = 0
    adapter_mb: int = 0


def windows_device():
    """Memory estimates only. An adapter is not evidence that Ollama is using its GPU."""
    available = adapter = 0
    if os.name == 'nt':
        import ctypes
        import winreg
        try:
            class Memory(ctypes.Structure):
                _fields_ = [('size', ctypes.c_uint32), ('load', ctypes.c_uint32),
                            ('total', ctypes.c_uint64), ('available', ctypes.c_uint64),
                            ('other', ctypes.c_uint64 * 5)]
            info = Memory()
            info.size = ctypes.sizeof(info)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(info)):
                available = info.available // MIB
        except (AttributeError, OSError):
            pass
        root = r'SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}'
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, root) as adapters:
                for index in range(min(64, winreg.QueryInfoKey(adapters)[0])):
                    try:
                        name = winreg.EnumKey(adapters, index)
                        if not name.isdigit():
                            continue
                        with winreg.OpenKey(adapters, name) as key:
                            value, _ = winreg.QueryValueEx(key, 'HardwareInformation.qwMemorySize')
                            if isinstance(value, int) and 0 < value < 1024 ** 4:
                                adapter = max(adapter, value // MIB)
                    except OSError:
                        continue
        except OSError:
            pass
    return Device(os.cpu_count() or 1, available, adapter)


@dataclass(frozen=True)
class Sample:
    device: Device
    capabilities: tuple[str, ...] = ()
    reason: str = 'unreachable'
    size_mb: int = 0
    vram_mb: int = 0

    @property
    def ready(self):
        return not self.reason and 'completion' in self.capabilities

    @property
    def pressure(self):
        free = self.device.available_mb
        return bool(free and (free < 1536 or (self.size_mb and not self.vram_mb
                    and self.size_mb > self.device.adapter_mb + max(0, free - 2048))))

    @property
    def accelerated(self):
        return self.vram_mb >= 2048 or self.device.adapter_mb >= 4096

    @property
    def lanes(self):
        # Raise concurrency only with measured GPU use and headroom.
        return 2 if (self.ready and not self.pressure and self.vram_mb >= 2048
                     and self.device.available_mb >= 4096 and self.device.cores >= 4) else 1


def adaptive(route):
    return (route.get('mode') == 'hybrid' and not route.get('offline')
            and isinstance(route.get('adaptive_cloud'), dict))


def guarded_cloud(route):
    return route.get('hybrid', {}).get('inference') == 'cloud'


def choose(raw, sample, *, prompt='', images=False, attachments=False, tools=None, team=False, paired=False):
    if not adaptive(raw):
        return dict(raw)
    cloud = raw['adaptive_cloud']
    local_ok = sample.ready
    cloud_ok = planning.cloud_inference(cloud) and bool(cloud.get('api_key'))
    cloud_tools = cloud.get('provider') == 'dashscope' or cloud.get('tools_verified') is True
    needs_tools = bool(tools or TOOL_TASK.search(prompt) or (not prompt and tools is None))
    private = bool(PRIVATE.search(prompt))
    want_local = bool(attachments or LOCAL_DATA.search(prompt))
    local_tools = 'tools' in sample.capabilities
    local_vision = 'vision' in sample.capabilities
    cloud_vision = cloud.get('provider') == 'dashscope' or cloud.get('model') in modelbest.VISION
    target, reason = 'local', 'local_ready'
    if not local_ok:
        target, reason = 'cloud', sample.reason or 'no_completion'
    elif images and not local_vision and cloud_vision:
        target, reason = 'cloud', 'vision'
    elif needs_tools and not local_tools and cloud_tools:
        target, reason = 'cloud', 'tools'
    elif sample.pressure:
        target, reason = 'cloud', 'memory'
    elif not want_local and not sample.accelerated and (team or planning.candidate(prompt) or len(prompt) > 1800):
        target, reason = 'cloud', 'complex'
    elif want_local:
        reason = 'private_data'
    if private:
        target, reason = 'local', 'local_only'
    if target == 'cloud' and local_ok and (not cloud_ok or (needs_tools and not cloud_tools)
                                           or (images and not cloud_vision)):
        target, reason = 'local', 'local_preferred'
    if (target == 'local' and not local_ok) or (target == 'cloud' and not cloud_ok):
        target, reason = 'unavailable', 'local_only' if private else 'no_provider'
    if target == 'cloud':
        selected = dict(cloud)
    else:
        selected = {k:v for k,v in raw.items() if k not in ('review', 'adaptive_cloud')}
        selected['mode'] = 'local'
        if private:
            selected['offline'] = True
        selected['_capabilities'] = sample.capabilities
    if target == 'unavailable' or (target == 'local' and not local_tools):
        selected['routing'] = {}
    selected['hybrid'] = dict(strategy='adaptive', inference=target, reason=reason,
                              cloud_provider=cloud.get('provider'), cloud_ready=cloud_ok,
                              local_ready=local_ok, local_tools=local_tools, local_vision=local_vision,
                              concurrency=(2 if cloud.get('provider') == 'modelbest' else 1)
                              if target == 'cloud' else (sample.lanes if target == 'local' else 0),
                              approval_required=target == 'cloud')
    if not paired:
        selected['hybrid'].update(cores=sample.device.cores, available_mb=sample.device.available_mb,
                                  adapter_mb=sample.device.adapter_mb, model_mb=sample.size_mb,
                                  vram_mb=sample.vram_mb, local_status=sample.reason or 'ready')
    return selected


class Scheduler:
    def __init__(self, runtime, inspect_local, device=windows_device, transport=None):
        self.runtime, self.inspect, self.device, self.transport = runtime, inspect_local, device, transport
        self.cache = {}
        self.lock = asyncio.Lock()
        self.pools = {}

    @staticmethod
    def key(raw):
        return (raw.get('base_url'), raw.get('model'))

    async def _sample(self, raw):
        device = await asyncio.to_thread(self.device)
        if not planning.validate_local(raw):
            return Sample(device, reason='invalid_local')
        try:
            caps = await asyncio.wait_for(self.inspect(raw), timeout=2.5)
        except HTTPException as exc:
            return Sample(device, reason='missing_model' if exc.status_code == 400 else 'unreachable')
        except (TimeoutError, OSError, httpx.HTTPError, ValueError):
            return Sample(device)
        if 'completion' not in caps:
            return Sample(device, tuple(caps), 'no_completion')
        async def read(client, path):
            try:
                answer = await client.get(raw['base_url'].rstrip('/') + path)
                answer.raise_for_status()
                for item in answer.json().get('models', []):
                    name = raw['model']
                    if (item.get('name') or item.get('model')) in (name, name + ':latest'):
                        return item
            except (ValueError, TypeError, AttributeError, httpx.HTTPError):
                pass
            return {}
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=1,
                                     transport=self.transport) as client:
            installed, loaded = await asyncio.gather(read(client, '/api/tags'), read(client, '/api/ps'))
        def mb(n):
            return n // MIB if type(n) is int and 0 < n < 1024**4 else 0
        return Sample(device, tuple(caps), '', mb(installed.get('size')), mb(loaded.get('size_vram')))

    async def refresh(self, *, force=False):
        raw = self.runtime('agent')
        if not adaptive(raw):
            return
        async with self.lock:
            key = self.key(raw)
            if not force and key in self.cache and self.cache[key][0] > time.monotonic():
                return
            sample = await self._sample(raw)
            self.cache = {key: (time.monotonic() + (CACHE_SECONDS if sample.ready else 4), sample)}

    def resolve(self, module='agent', **task):
        raw = self.runtime(module)
        if module != 'agent' or not adaptive(raw):
            return raw
        sample = self.cache.get(self.key(raw), (0, Sample(Device(1))))[1]
        return choose(raw, sample, **task)

    def wrap(self, model, route, current):
        from .hybrid_model import ScheduledModel
        pool = self.pools.setdefault(route['provider'], Capacity())
        pool.limit = route['hybrid']['concurrency']
        return ScheduledModel(model, pool, current)


class Capacity:
    """Shared across all turns of one provider. No replay on failure or cancellation."""
    def __init__(self):
        self.limit = 1
        self.busy = 0
        self.condition = asyncio.Condition()
        self.retry_at = 0.0

    @asynccontextmanager
    async def slot(self):
        async with self.condition:
            await self.condition.wait_for(lambda: self.busy < self.limit)
            self.busy += 1
        try:
            yield
        finally:
            async with self.condition:
                self.busy -= 1
                self.condition.notify_all()
