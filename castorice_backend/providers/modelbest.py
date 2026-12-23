"""ModelBest public endpoints and conservative model allow-list. Never infer free usage from names."""
from __future__ import annotations

import json
import os

import httpx

BASE = 'https://api.modelbest.cn/v1'
VISION = ('MiniCPM-V-4.7-35B-A3B', 'MiniCPM-V-4.7-1B')
TEXT = ('MiniCPM5-15B-A2.5B', 'MiniCPM5-2B', 'MiniCPM5-1B')
MODELS = VISION + TEXT
PROBE_TTL = 24 * 3600


def user_key():
    """A running desktop process can predate a change under Windows User Variables."""
    if os.name == 'nt':
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment') as key:
                value, kind = winreg.QueryValueEx(key, 'MODEL_BEST')
            if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                return value.strip()
        except OSError:
            pass
    return os.getenv('MODEL_BEST', '').strip()


def valid(route):
    return (route.get('provider') == 'modelbest' and route.get('base_url') == BASE
            and (route.get('model') in MODELS or route.get('catalog_verified') is True)
            and (route['model'] in VISION or route.get('allow_points') is True))


def detail(status):
    return {401: '面壁 API Key 无效或已失效', 402: '面壁账户额度不足，请核对模型价格和积分',
            403: '面壁未开放此模型或此密钥无权限', 404: '面壁未提供此模型或接口',
            429: '面壁请求限流，请稍后再试'}.get(status, f'面壁服务返回 HTTP {status}')


async def probe(route, *, transport=None):
    """One synthetic call. No tool is executed and no user text, history or files are used."""
    ds = route.get('provider')=='dashscope' and route.get('base_url','').rstrip('/')=='https://dashscope.aliyuncs.com/compatible-mode/v1'
    if not (ds or valid(route)) or not route.get('api_key'):
        raise ValueError('请先选择可用的面壁模型并保存独立密钥')
    body = dict(model=route['model'], max_tokens=256, stream=False,
                messages=[dict(role='user', content='Call check_sample exactly once with value 37. Do not answer in text.')],
                tools=[dict(type='function', function=dict(name='check_sample', description='Protocol test only',
                           parameters=dict(type='object', properties={'value': {'type': 'integer'}}, required=['value'])))])
    if ds:
        body["enable_thinking"]=False
    async with httpx.AsyncClient(timeout=45, trust_env=False, follow_redirects=False, transport=transport) as client:
        response = await client.post(route['base_url'].rstrip('/') + '/chat/completions', json=body,
                                     headers={'Authorization': 'Bearer ' + route['api_key']})
        if response.status_code != 200:
            raise ValueError(detail(response.status_code))
        try:
            choice, = response.json()['choices']
            call, = choice['message']['tool_calls']
            fn = call['function']
            return bool(choice['finish_reason'] == 'tool_calls' and call['type'] == 'function'
                        and isinstance(call['id'], str) and call['id'] and fn['name'] == 'check_sample'
                        and json.loads(fn['arguments']) == {'value': 37})
        except (TypeError, ValueError, KeyError):
            return False
