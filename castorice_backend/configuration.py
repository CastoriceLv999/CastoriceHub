"""Local application configuration. Credentials never appear in public responses."""
import base64
import time
import hashlib
from providers import modelbest
from agent.pricing import MODEL_PRICES
import copy
import ctypes
import json
import math
import os
import threading
import re
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import HTTPException
from agent.custom_mcp import profiles as custom_profiles

MODULES = ('chat', 'vision', 'document', 'embedding', 'agent', 'web_search', 'image', 'video')
DEFAULT_MODELS = dict(zip(MODULES, ('qwen4-35b-a3b', 'qwen4-35b-a3b', 'qwen4-35b-a3b', 'text-embedding-v3', 'qwen4-35b-a3b', 'qwen4-35b-a3b', 'qwen-image-3.0', 'wan3.0-video-prime')))
# Modules served only by DashScope's own tools or generation APIs. The agent may also use a model on
# the local Ollama server; its web searches then go to the 'web_search' model (agent/web_search.py).
DASHSCOPE_ONLY = ('web_search', 'image', 'video')
AGENT_PROVIDERS = ('ollama',)
AGENT_LOCAL_MODEL = os.getenv('AGENT_LOCAL_MODEL') or 'minicpm5:15b-a2.5b'
AGENT_CLOUD_MODEL = 'qwen4-35b-a3b'


def environment_key(connection):
    if connection.get('use_environment_key') is not True:
        return ''
    if (connection['id'] == 'modelbest_cn' and connection['provider'] == 'modelbest'
            and connection['base_url'] == modelbest.BASE):
        return modelbest.user_key()
    if connection['id'] == 'bailian' and connection['provider'] == 'dashscope':
        return os.getenv('DASHSCOPE_API_KEY', '')
    return ''
# Agent cost caps in CNY (agent/pricing.py); 0 means no cap.
DEFAULT_BUDGET = {'turn_cost_cap': 10.0, 'daily_cost_cap': 50.0}
MAX_BUDGET = 100_000
# Folders the Agent's file tools may read (agent/files.py). A folder covers its subfolders. Each one
# costs about 1.3 ms of checks once per Agent reply on Windows (1,000 folders: about 1.3 s), and the
# model's instructions name only the first 30.
MAX_FOLDERS = 1000
MAX_FOLDER_LENGTH = 1000

def protect(value, decrypt=False):
    if not value:
        return ''
    if os.name != 'nt':
        if decrypt:
            return base64.b64decode(value).decode()
        return base64.b64encode(value.encode()).decode()
    from ctypes import wintypes
    class Blob(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]
    raw = base64.b64decode(value) if decrypt else value.encode()
    buffer = ctypes.create_string_buffer(raw)
    source = Blob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    output = Blob()
    function = ctypes.windll.crypt32.CryptUnprotectData if decrypt else ctypes.windll.crypt32.CryptProtectData
    if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
        raise RuntimeError('无法处理当前 Windows 用户的密钥，请重新填写 API Key')
    try:
        result = ctypes.string_at(output.data, output.size)
        return result.decode() if decrypt else base64.b64encode(result).decode()
    finally:
        ctypes.windll.kernel32.LocalFree(output.data)

def validate_url(value):
    parsed = urlsplit(value)
    if parsed.username or parsed.password or parsed.query or parsed.fragment or not parsed.hostname:
        raise HTTPException(400, '服务地址不能包含密钥、查询参数或登录信息')
    if parsed.scheme != 'https' and not (parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1', 'localhost', '::1')):
        raise HTTPException(400, '云端地址必须使用 HTTPS；HTTP 仅用于本机服务')
    return value.rstrip('/')

def validate_folders(value, granted=()):
    """The folders the Agent may read, normalized and without duplicates. A folder must be a local,
    absolute, existing folder, and not a whole drive. A folder that was granted before is kept even if
    it is missing now (on an unplugged drive, say), so it does not block saving other settings."""
    if not isinstance(value, list) or len(value) > MAX_FOLDERS:
        raise HTTPException(400, f'最多可以授权 {MAX_FOLDERS} 个文件夹')
    known = {os.path.normcase(os.path.normpath(folder)) for folder in granted}
    folders, seen = [], set()
    for raw in value:
        if not isinstance(raw, str) or not raw.strip() or len(raw) > MAX_FOLDER_LENGTH or any(ord(char) < 32 for char in raw):
            raise HTTPException(400, '文件夹路径无效')
        folder = raw.strip().strip('"')
        if folder.startswith(('\\\\', '//', '\\/', '/\\')):
            raise HTTPException(400, f'不能授权网络路径，请选择本机文件夹：{folder}')
        folder = os.path.normpath(folder)
        path = Path(folder)
        if not path.is_absolute():
            raise HTTPException(400, f'请填写文件夹的完整路径，例如 D:\\资料：{folder}')
        if path.parent == path:
            raise HTTPException(400, f'不能授权整个磁盘，请选择其中的文件夹：{folder}')
        key = os.path.normcase(folder)
        if key in seen:
            continue
        if key not in known and not path.is_dir():
            raise HTTPException(400, f'文件夹不存在：{folder}')
        seen.add(key)
        folders.append(folder)
    return folders

class Configuration:
    def __init__(self, directory):
        self.path = Path(directory) / 'settings.json'
        self.lock = threading.RLock()
        self._mb_verified = None
        self.value = {'revision': 0, 'disabled_skills': [], 'mcp_custom': [], 'routing': {'enabled': True, 'mcp': False},
                      'mcp': {'playwright': True, 'windows': True, 'filesystem': False,
                              'office': False, 'git': False}, 'connections': [
            {'id': 'bailian', 'name': '阿里云百炼', 'provider': 'dashscope', 'base_url': os.getenv('RESPONSES_BASE_URL', 'https://dashscope.aliyuncs.com/compatible-mode/v1'), 'secret': '', 'use_environment_key': True},
            {'id': 'ollama', 'name': '本机 Ollama', 'provider': 'ollama', 'base_url': 'http://127.0.0.1:11434', 'secret': ''}],
            'modules': {name: {'connection': 'bailian', 'model': os.getenv({'chat': 'CHAT_MODEL', 'agent': 'AGENT_MODEL', 'image': 'IMAGE_MODEL', 'video': 'VIDEO_MODEL'}.get(name, ''), model)} for name, model in DEFAULT_MODELS.items()},
            'appearance': {'user_name': '你', 'assistant_name': 'Castorice', 'user_avatar': '', 'assistant_avatar': '', 'avatar_shape': 'circle',
                           'background_mode': 'default', 'background_asset': '', 'background_color': '#100b25', 'background_fit': 'cover', 'background_dim': 0, 'background_blur': 0,
                           'pause_hidden': True, 'reduce_motion': False, 'font_size': 16, 'music_enabled': True, 'music_volume': 0.45,
                           'send_key': 'enter', 'system_prompt': ''},
            'budget': dict(DEFAULT_BUDGET), 'folders': [], 'desktop_grants': [],
            'coordination': {'mode': 'local', 'offline': False, 'cloud_connection': 'bailian', 'cloud_model': AGENT_CLOUD_MODEL,
                             'modelbest_model': modelbest.VISION[0], 'modelbest_allow_points': False,
                             'hybrid_strategy': 'adaptive', 'hybrid_provider': 'modelbest'}}
        self.value['modules']['agent'] = {'connection': 'ollama', 'model': AGENT_LOCAL_MODEL}
        # Shown to the settings page, which offers a module's default again when it moves back to DashScope.
        self.default_models = {name: route['model'] for name, route in self.value['modules'].items()}
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding='utf-8'))
                defaults = self.value['modules']
                self.value.update({key: loaded[key] for key in ('revision', 'connections', 'modules','platforms','active_platform') if key in loaded})
                # Settings saved before a module existed get its default route. Routes of modules that no
                # longer exist (the unused image search modules, removed 2026-12-17) are dropped.
                modules = {**defaults, **self.value['modules']}
                self.value['modules'] = {name: modules[name] for name in MODULES}
                providers = {c['id']: c['provider'] for c in self.value['connections']}
                agent = self.value['modules']['agent']
                if providers.get(agent['connection']) != 'ollama':
                    # Migrate old cloud-only routes without opting into external disclosure.
                    if providers.get(agent['connection']) == 'dashscope':
                        self.value['coordination']['cloud_connection'] = agent['connection']
                    local_id = next((k for k, v in providers.items() if v == 'ollama'), None)
                    if not local_id:
                        local_id = 'local_' + os.urandom(5).hex()
                        self.value['connections'].append(dict(id=local_id, name='Ollama', provider='ollama',
                                                              base_url='http://127.0.0.1:11434', secret=''))
                    self.value['modules']['agent'] = {'connection': local_id, 'model': AGENT_LOCAL_MODEL}
                cache=loaded.get('model_catalog',{})
                if isinstance(cache,dict):
                    for pr in ('dashscope','modelbest'):
                        names=cache.get(pr)
                        if isinstance(names,list) and 0<len(names)<=64 and all(isinstance(n,str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:+/-]{0,119}',n) for n in names):
                            self.value.setdefault('model_catalog',{})[pr]=list(dict.fromkeys(names))
                policy = loaded.get('coordination', {})
                if policy.get('mode') == 'hybrid' and 'hybrid_strategy' not in policy:
                    self.value['coordination']['hybrid_strategy'] = 'review'
                switches = loaded.get('mcp', {})
                try:
                    self.value['mcp_custom'] = custom_profiles(loaded.get('mcp_custom', []))
                except (TypeError, ValueError, RecursionError):
                    self.value['mcp_custom'] = []
                routing = loaded.get('routing', {})
                if isinstance(routing, dict):
                    self.value['routing'] = {'enabled': routing.get('enabled', True) is True,
                                             'mcp': routing.get('mcp') is True}
                disabled = loaded.get('disabled_skills', [])
                if isinstance(disabled, list):
                    self.value['disabled_skills'] = [name for name in disabled if isinstance(name, str)
                                                      and re.fullmatch('[a-z0-9-]{1,64}', name)][:256]
                if isinstance(switches, dict):
                    for key in self.value['mcp']:
                        self.value['mcp'][key] = switches.get(key, self.value['mcp'][key]) is True
                self.value['coordination'].update({k: policy[k] for k in self.value['coordination'] if k in policy})
                self.value['appearance'].update(loaded.get('appearance', {}))
                self.value['budget'].update({key: value for key, value in loaded.get('budget', {}).items() if key in DEFAULT_BUDGET})
                folders = loaded.get('folders')
                if isinstance(folders, list):
                    self.value['folders'] = [folder for folder in folders if isinstance(folder, str)][:MAX_FOLDERS]
                grants = loaded.get('desktop_grants')
                if isinstance(grants, list):
                    self.value['desktop_grants'] = [
                        entry for entry in grants if isinstance(entry, dict)
                        and entry.get('kind') in ('app', 'package', 'folder')
                        and all(isinstance(entry.get(key), str) and entry[key] for key in ('id', 'name', 'location'))
                        and re.fullmatch('[0-9a-f]{64}', entry['id'])]
            except (ValueError, OSError, TypeError):
                raise RuntimeError('设置文件无法读取，请先备份并检查 settings.json')

        if not any(c['id'] == 'modelbest_cn' for c in self.value['connections']):
            self.value['connections'].append(dict(id='modelbest_cn', name='面壁智能 ModelBest', provider='modelbest',
                                                  base_url=modelbest.BASE, secret='', use_environment_key=True))
        for connection in self.value['connections']:
            if connection['id'] == 'modelbest_cn' and connection['provider'] == 'modelbest':
                # The original ModelBest slot always stored False and had no fallback switch.
                if 'modelbest_env_version' not in connection:
                    connection['use_environment_key'] = True
                connection['modelbest_env_version'] = 1

    def mb_signature(self, route=None):
        policy = self.value['coordination']
        key = (route or self.connection('modelbest_cn'))['api_key']
        return ((route or {}).get('model',policy['modelbest_model']), hashlib.sha256(key.encode()).digest())

    def function_verified(self, route=None):
        return bool(self._mb_verified and time.monotonic() < self._mb_verified[1]
                    and self._mb_verified[0] == self.mb_signature(route))

    def public(self):
        with self.lock:
            result = copy.deepcopy(self.value)
            for platform in result.get('platforms',[]):
                if platform['id']==result.get('active_platform'):
                    result['active_agent_platform']={k:platform[k] for k in ('name','model','base_url')}
            result.pop('platforms',None)
            result.pop('active_platform',None)
            result['modelbest'] = dict(vision=[n for n in self.models('modelbest') if n in modelbest.VISION], text=[n for n in self.models('modelbest') if n not in modelbest.VISION], tools_verified=self.function_verified())
        for connection in result['connections']:
            connection.setdefault('use_environment_key', connection['id'] == 'bailian')
            saved = bool(connection.pop('secret', ''))
            connection['has_key'] = saved or bool(environment_key(connection))
            if connection['provider'] == 'modelbest':
                connection.pop('modelbest_env_version', None)
                connection['key_source'] = 'saved' if saved else 'MODEL_BEST' if connection['has_key'] else 'none'
        result['dashscope_models'] = self.models('dashscope')
        result['credential_storage'] = 'Windows 用户加密' if os.name == 'nt' else '本地文件（仅当前用户权限）'
        result['default_models'] = dict(self.default_models)
        return result

    def models(self, provider):
        with self.lock:
            defaults=modelbest.MODELS if provider=='modelbest' else MODEL_PRICES
            return list(self.value.get('model_catalog',{}).get(provider,defaults))

    def connection(self, identity):
        with self.lock:
            item = next((copy.deepcopy(c) for c in self.value['connections'] if c['id'] == identity), None)
        if not item:
            raise HTTPException(400, '连接不存在，请重新选择')
        if item['provider'] == 'modelbest' and (identity != 'modelbest_cn' or item['base_url'] != modelbest.BASE):
            raise HTTPException(400, '面壁连接地址无效')
        item.setdefault('use_environment_key', identity == 'bailian')
        item['api_key'] = protect(item.pop('secret', ''), True) or environment_key(item)
        if item['provider'] == 'modelbest':
            item['allow_points'] = self.value['coordination']['modelbest_allow_points']
        return item

    def _modelbest_route(self, policy):
        mb = dict(self.connection('modelbest_cn'), connection='modelbest_cn', mode='cloud', offline=False,
                  model=policy['modelbest_model'], routing={'enabled': False, 'mcp': False})
        mb['catalog_verified']=mb['model'] in self.models('modelbest')
        mb['tools_verified'] = self.function_verified(mb)
        if not modelbest.valid(mb):
            raise HTTPException(400, '请核对面壁模型和计费选项')
        return mb

    def runtime(self, module):
        with self.lock:
            if module=='agent' and self.value.get('active_platform'):
                from agent.platform_catalog import runtime
                return runtime(self.value)
            policy = self.value['coordination']
            if module == 'agent' and policy['mode'] == 'modelbest' and policy['offline'] is False:
                return self._modelbest_route(policy)
            route = dict(self.value['modules'][module])
            result = {**self.connection(route['connection']), 'model': route['model']}
            if module == 'agent':
                policy = self.value['coordination']
                result['offline'] = policy['offline'] is not False
                result['routing'] = dict(self.value['routing'])
                if policy['mode'] == 'cloud' and not result['offline']:
                    cloud = self.connection(policy['cloud_connection'])
                    if (cloud['provider'] != 'dashscope' or not isinstance(policy['cloud_model'], str) or policy['cloud_model'] not in self.models('dashscope')
                            or cloud['base_url'].rstrip('/') != 'https://dashscope.aliyuncs.com/compatible-mode/v1'):
                        raise HTTPException(400, '纯云端模式需要百炼官方连接')
                    return {**cloud, 'catalog_verified': True, 'connection': policy['cloud_connection'], 'model': policy['cloud_model'],
                            'mode': 'cloud', 'offline': False, 'routing': dict(self.value['routing'])}
                result['mode'] = 'hybrid' if policy['mode'] == 'hybrid' and not result['offline'] else 'local'
                if result['mode'] == 'hybrid':
                    cloud = self.connection(policy['cloud_connection'])
                    if cloud['provider'] != 'dashscope':
                        raise HTTPException(400, '协作复核需要百炼连接')
                    result['review'] = {**cloud, 'catalog_verified': policy['cloud_model'] in self.models('dashscope'), 'model': policy['cloud_model']}
                    if policy['hybrid_strategy'] == 'adaptive':
                        if policy['hybrid_provider'] == 'modelbest':
                            result['adaptive_cloud'] = self._modelbest_route(policy)
                        else:
                            result['adaptive_cloud'] = dict(result['review'], mode='cloud', offline=False,
                                                            connection=policy['cloud_connection'],
                                                            routing={'enabled': False, 'mcp': False})
            return result

    def save(self, incoming):
        with self.lock:
            if incoming.get('revision') != self.value['revision']:
                raise HTTPException(409, '设置已在其他窗口更新，请重新载入后编辑')
            old = {c['id']: c for c in self.value['connections']}
            connections = []
            seen = set()
            for item in incoming.get('connections', []):
                identity = str(item.get('id', ''))
                if not identity or len(identity) > 80 or identity in seen:
                    raise HTTPException(400, '连接标识无效或重复')
                seen.add(identity)
                provider = item.get('provider')
                if (identity == 'modelbest_cn') != (provider == 'modelbest'):
                    raise HTTPException(400, '面壁连接必须独立配置')
                if provider == 'modelbest' and item.get('base_url') != modelbest.BASE:
                    raise HTTPException(400, '面壁仅允许官方中国站接口')
                if provider not in ('dashscope', 'ollama', 'compatible', 'modelbest'):
                    raise HTTPException(400, '不支持的连接类型')
                if provider == 'dashscope' and item.get('base_url', '').rstrip('/') != 'https://dashscope.aliyuncs.com/compatible-mode/v1':
                    raise HTTPException(400, '当前百炼原生功能仅适配中国站；其他地址请使用兼容连接进行聊天')
                previous = old.get(identity, {})
                secret = previous.get('secret', '') if previous.get('provider') == provider else ''
                use_environment_key = item.get('use_environment_key', previous.get(
                    'use_environment_key', identity in ('bailian', 'modelbest_cn'))) is True
                if item.get('clear_key'):
                    secret = ''
                    use_environment_key = False
                elif item.get('api_key'):
                    if len(item['api_key']) > 4096:
                        raise HTTPException(400, '密钥过长')
                    secret = protect(item['api_key'].strip())
                connections.append({'id': identity, 'name': str(item.get('name', '')).strip()[:80] or identity,
                                    'provider': provider, 'base_url': validate_url(str(item.get('base_url', ''))), 'secret': secret, 'use_environment_key': use_environment_key})
                if provider == 'modelbest':
                    connections[-1]['modelbest_env_version'] = 1
            modules = incoming.get('modules', {})
            for name in MODULES:
                route = modules.get(name, {})
                if route.get('connection') not in seen or not isinstance(route.get('model'), str) or not route['model'].strip() or len(route['model']) > 160:
                    raise HTTPException(400, f'{name} 的连接或模型无效')
                provider = next(c['provider'] for c in connections if c['id'] == route['connection'])
                if provider == 'modelbest' and (name not in ('chat', 'vision', 'document')
                                                or route['model'] not in modelbest.VISION):
                    raise HTTPException(400, '面壁普通聊天、看图和文档回答请使用列出的 MiniCPM-V 模型')
                if name == 'agent' and provider not in AGENT_PROVIDERS:
                    raise HTTPException(400, 'Agent 的主模型需要使用本机 Ollama 连接')
                if name in DASHSCOPE_ONLY and provider != 'dashscope':
                    raise HTTPException(400, f'{name} 当前仅接入百炼工具或生成服务；不能仅改模型名称代替接入')
            policy = incoming.get('coordination', self.value['coordination'])
            if isinstance(policy, dict):
                policy = {**{k:self.value['coordination'][k] for k in (
                    'offline', 'modelbest_model', 'modelbest_allow_points', 'hybrid_strategy', 'hybrid_provider')}, **policy}
            if (not isinstance(policy, dict) or policy.get('mode') not in ('local', 'hybrid', 'cloud', 'modelbest')
                    or policy.get('modelbest_model') not in self.models('modelbest')
                    or type(policy.get('modelbest_allow_points')) is not bool
                    or policy.get('hybrid_strategy') not in ('review', 'adaptive')
                    or policy.get('hybrid_provider') not in ('modelbest', 'dashscope')
                    or ((policy.get('mode') == 'modelbest' or (policy.get('mode') == 'hybrid'
                         and policy['hybrid_strategy'] == 'adaptive' and policy['hybrid_provider'] == 'modelbest'))
                        and ('modelbest_cn' not in seen or (
                        policy['modelbest_model'] not in modelbest.VISION and not policy['modelbest_allow_points'])))
                    or type(policy.get('offline')) is not bool
                    or not isinstance(policy.get('cloud_model'), str) or policy['cloud_model'] not in self.models('dashscope')
                    or not any(c['id'] == policy.get('cloud_connection') and c['provider'] == 'dashscope'
                               for c in connections)):
                raise HTTPException(400, '请选择有效的运行模式和百炼复核连接')
            policy = {k: policy[k] for k in self.value['coordination']}
            appearance = dict(self.value['appearance'])
            appearance.update({k: v for k, v in incoming.get('appearance', {}).items() if k in appearance})
            for key, minimum, maximum in [('background_dim', 0, .85), ('background_blur', 0, 20), ('font_size', 12, 24), ('music_volume', 0, 1)]:
                if type(appearance[key]) not in (int, float) or not minimum <= appearance[key] <= maximum:
                    raise HTTPException(400, '外观参数超出范围')
            for key in ('pause_hidden', 'reduce_motion', 'music_enabled'):
                if type(appearance[key]) is not bool:
                    raise HTTPException(400, '外观开关值无效')
            for key, choices in {'background_mode': ('default', 'video', 'image', 'color', 'gradient'), 'background_fit': ('cover', 'contain'), 'avatar_shape': ('circle', 'rounded'), 'send_key': ('enter', 'ctrl-enter')}.items():
                if appearance[key] not in choices:
                    raise HTTPException(400, '不支持的显示选项')
            for key in ('user_avatar', 'assistant_avatar', 'background_asset'):
                value = appearance[key]
                if not isinstance(value, str) or value and (not value.startswith('/settings-assets/') or '..' in value or '/' in value[len('/settings-assets/'):]):
                    raise HTTPException(400, '媒体文件路径无效')
            for key in ('user_name', 'assistant_name', 'system_prompt', 'background_color'):
                if not isinstance(appearance[key], str) or len(appearance[key]) > (8000 if key == 'system_prompt' else 100):
                    raise HTTPException(400, '名称或角色设定过长')
            if not re.fullmatch(r'#[0-9a-fA-F]{6}', appearance['background_color']):
                raise HTTPException(400, '背景颜色格式无效')
            budget = dict(self.value['budget'])
            budget.update({k: v for k, v in (incoming.get('budget') or {}).items() if k in budget})
            for key, value in budget.items():
                if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= MAX_BUDGET:
                    raise HTTPException(400, f'费用上限须为 0 到 {MAX_BUDGET} 之间的数字（0 表示不限制）')
            folders = validate_folders(incoming['folders'], self.value['folders']) if 'folders' in incoming else list(self.value['folders'])
            # A settings edit may revoke, but only the approval card can grant a desktop permission.
            current = {entry['id']: entry for entry in self.value['desktop_grants']}
            grants = incoming.get('desktop_grants', self.value['desktop_grants'])
            if not isinstance(grants, list) or any(
                not isinstance(entry, dict) or not isinstance(entry.get('id'), str)
                or current.get(entry['id']) != entry for entry in grants
            ):
                raise HTTPException(400, '只能通过确认卡授予桌面权限')
            retained = {entry['id'] for entry in grants}
            switches = incoming.get('mcp', self.value['mcp'])
            try:
                custom = custom_profiles(incoming.get('mcp_custom', self.value['mcp_custom']))
            except (TypeError, ValueError, RecursionError):
                raise HTTPException(400, '自定义 MCP 服务设置无效，请检查服务名、地址与工具参数。') from None
            routing = incoming.get('routing', self.value['routing'])
            if (not isinstance(routing, dict) or routing.keys() != self.value['routing'].keys()
                    or any(type(v) is not bool for v in routing.values())):
                raise HTTPException(400, '智能选择设置无效')
            disabled = incoming.get('disabled_skills', self.value['disabled_skills'])
            if (not isinstance(disabled, list) or len(disabled) > 256
                    or any(not isinstance(n, str) or not re.fullmatch('[a-z0-9-]{1,64}', n) for n in disabled)):
                raise HTTPException(400, '技能设置无效')
            if isinstance(switches, dict) and switches.keys() == {'windows', 'playwright'}:
                switches = {**self.value['mcp'], **switches}
            if (not isinstance(switches, dict) or switches.keys() != self.value['mcp'].keys()
                    or any(type(v) is not bool for v in switches.values())):
                raise HTTPException(400, 'MCP 服务设置无效')
            candidate = {'revision': self.value['revision'] + 1, 'connections': connections, 'modules': {k: {'connection': modules[k]['connection'], 'model': modules[k]['model'].strip()} for k in MODULES}, 'appearance': appearance,
                         'budget': {key: float(value) for key, value in budget.items()}, 'folders': folders, 'coordination': policy,
                         'disabled_skills': sorted(set(disabled)), 'mcp': dict(switches), 'mcp_custom': custom,
                         'routing': dict(routing), 'model_catalog': copy.deepcopy(self.value.get('model_catalog',{})),
                         'desktop_grants': [entry for key, entry in current.items() if key in retained]}
            candidate['platforms']=copy.deepcopy(self.value.get('platforms',[]))
            if self.value.get('active_platform') and policy==self.value['coordination'] and incoming.get('use_builtin_agent') is not True:
                candidate['active_platform']=self.value['active_platform']
            self._write(candidate)
        return self.public()

    def desktop_allowed(self, target):
        with self.lock:
            identity = target.grant_id
            return any(entry['id'] == identity for entry in self.value['desktop_grants'])

    def grant_desktop(self, target):
        """Save one user-selected target. Re-approving an updated app replaces the stale entry."""
        with self.lock:
            if self.desktop_allowed(target):
                return True
            entries = [entry for entry in self.value['desktop_grants']
                       if entry['kind'] != target.kind or os.path.normcase(entry['location']) != target.key]
            entries.append({'id': target.grant_id, 'name': target.name, 'kind': target.kind, 'location': target.location})
            self._write({**self.value, 'revision': self.value['revision'] + 1, 'desktop_grants': entries})
            return True

    def grant_folder(self, folder):
        """Adds a folder the Agent may read without asking, as "Always allow" on its approval card
        does, and saves the settings. False if it cannot be added: the list is full, or the folder is
        not a local folder. The revision changes, so a settings page still editing the old list gets
        a conflict instead of removing the folder again."""
        with self.lock:
            current = list(self.value['folders'])
            key = os.path.normcase(os.path.normpath(str(folder)))
            if any(os.path.normcase(os.path.normpath(item)) == key for item in current):
                return True
            try:
                folders = validate_folders([*current, str(folder)], current)
            except HTTPException:
                return False
            self._write({**self.value, 'revision': self.value['revision'] + 1, 'folders': folders})
        return True

    def _write(self, candidate):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix('.tmp')
        temporary.write_text(json.dumps(candidate, ensure_ascii=False, indent=2), encoding='utf-8')
        if os.name != 'nt':
            temporary.chmod(0o600)
        temporary.replace(self.path)
        self.value = candidate
