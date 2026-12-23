"""Paired native configuration for user-defined Chat Completions providers."""
import asyncio
import ipaddress
import json
import re
import socket
import uuid
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException

MODEL = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_:/+.-]{0,119}')
ICONS = ('cloud','star','spark','globe')


def fail(code='invalid_platform'):
    raise HTTPException(422, {'code': code})


def normalize(base):
    if not re.fullmatch(r'https://[a-zA-Z0-9.-]+(?::443)?(?:/[a-zA-Z0-9._~-]+)*/?', base):
        fail()
    addr = urlsplit(base)
    host = addr.hostname
    if not host or host.endswith(('.localhost','.local','.internal','.lan')) or '.' not in host or '..' in base or host.endswith('.') or '/./' in base:
        fail()
    return 'https://' + host + addr.path.rstrip('/')


class PublicTransport(httpx.AsyncHTTPTransport):
    """Connect to an explicitly checked address, retaining the original Host and TLS name."""
    def __init__(self):
        super().__init__(trust_env=False, limits=httpx.Limits(max_keepalive_connections=0))

    async def handle_async_request(self, request):
        host = request.url.host
        if request.url.scheme != 'https' or request.url.port not in (443,None):
            raise ValueError('HTTPS required')
        rows = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(
            host,443,type=socket.SOCK_STREAM),8)
        ips = [ipaddress.ip_address(r[4][0]) for r in rows]
        if not ips or any(not ip.is_global or ip.is_multicast or ip.is_reserved for ip in ips):
            raise ValueError('public HTTPS required')
        ip = min(ips,key=lambda x:x.version)
        request.extensions['sni_hostname'] = host
        request.url = request.url.copy_with(host=str(ip))
        return await super().handle_async_request(request)


def client():
    return httpx.AsyncClient(transport=PublicTransport(),trust_env=False,follow_redirects=False,timeout=25)


def public(v):
    return [{k:p[k] for k in ('id','name','icon','base_url','model','models','enabled')} |
            {'protocol':'openai_chat','has_key':bool(p['secret'])} for p in v.get('platforms',[])]


def runtime(v):
    from configuration import protect
    p = next((x for x in v.get('platforms',[]) if x['id']==v['active_platform'] and x['enabled']),None)
    if not p or p['model'] not in p['models']:
        raise HTTPException(409,'共享平台不可用')
    return dict(provider='openai_chat',connection=p['id'],base_url=normalize(p['base_url']),
                api_key=protect(p['secret'],True), model=p['model'], tools_verified=True,
                mode='cloud',offline=False,routing={'enabled':False,'mcp':False})


def prepare(v,body):
    from configuration import protect
    action = body.platform_action
    items = v.setdefault('platforms',[])
    p = next((x for x in items if x['id']==body.platform_id),None)
    if body.platform_id and not p:
        fail()
    allowed = {'owner_window','revision','theme','mode','platform_id','platform_action'}
    if action in ('save','discover'):
        allowed.update(('platform_name','platform_url','platform_icon','platform_model','api_key','protocol'))
    elif action in ('select','remove_model'):
        allowed.add('platform_model')
    if body.model_fields_set - allowed:
        fail()
    v['revision']+=1
    if action in ('save','discover'):
        addr=normalize(body.platform_url.strip())
        name=body.platform_name.strip()
        if (not re.fullmatch(r'[\w .()+-]{1,28}',name) or name.casefold() in (
            'ollama','云端面壁','云端百炼','百炼','面壁','modelbest','dashscope') or
            any(x is not p and x['name'].casefold()==name.casefold() for x in items)):
            fail('invalid_name')
        key=body.api_key.get_secret_value() if body.api_key else ''
        if not key and (not p or p['base_url']!=addr):
            fail('new_key_required')
        if key and (not re.fullmatch(r'[!-~]{1,4096}',key) or key in (name,body.platform_model) or key in addr.split('/')):
            fail()
        if not p:
            if len(items)>=64:
                fail()
            p=dict(id=uuid.uuid4().hex,models=[])
            items.append(p)
        if key:
            p.update(secret=protect(key),models=[])
        p.update(base_url=addr,icon=body.platform_icon,name=name,enabled=True)
        if action=='discover':
            return f'仅从 {addr} 获取模型列表。将发送该平台密钥，不保存配置。'
        model=body.platform_model
        if not MODEL.fullmatch(model) or model.lower().startswith('sk-') or '..' in model or len(p['models'])>=64 and model not in p['models']:
            fail()
        p['model']=model
        if model not in p['models']:
            p['models'].insert(0,model)
        summary=f'{addr}\n{name} · {model}\n工具验证成功后保存并全局启用。对话将发往此服务，可能产生费用。'
        if key:
            summary+='\n将保存新密钥，重新建立已验证模型列表。'
    else:
        if not p:
            fail()
        if action=='select':
            if not p['enabled'] or body.platform_model not in p['models']:
                fail()
            p['model']=body.platform_model
            summary=f"{p['base_url']}\n所有应用切换到 {p['name']} · {p['model']}。对话将发往此服务，可能产生费用。"
        else:
            if action in ('delete','disable') and p['id']==v.get('active_platform'):
                fail('platform_in_use')
            if action=='remove_model':
                if body.platform_model==p['model'] or body.platform_model not in p['models']:
                    fail('model_in_use')
                p['models'].remove(body.platform_model)
                return f"从 {p['name']} 的共享目录移除 {body.platform_model}"
            if action=='delete':
                items.remove(p)
            elif action in ('enable','disable'):
                p['enabled']=action=='enable'
            elif action in ('up','down'):
                index=items.index(p)
                dest=index+(-1 if action=='up' else 1)
                if not 0<=dest<len(items):
                    fail()
                items[index],items[dest]=items[dest],items[index]
            else:
                fail()
            label={'delete':'删除平台和密钥','enable':'启用','disable':'停用','up':'上移','down':'下移'}[action]
            return f"全部应用 · {label} · {p['name']}\n{p['base_url']}"
    v['coordination'].update(offline=False,mode='local')
    v['active_platform']=p['id']
    return summary


async def check(candidate, body):
    from configuration import protect
    items=candidate['platforms']
    p=next(x for x in items if x['id']==body.platform_id) if body.platform_id else items[-1]
    key=protect(p['secret'],True)
    headers={'Authorization':'Bearer '+key}
    discover=body.platform_action=='discover'
    if discover:
        method,path,opts='GET','/models',{}
    else:
        method,path='POST','/chat/completions'
        opts=dict(json=dict(model=p['model'],stream=False,max_tokens=512,
            messages=[{'role':'user','content':'Call check_sample once with value 37.'}],
            tools=[dict(type='function',function=dict(name='check_sample',description='Protocol test only',
            parameters=dict(type='object',properties={'value':{'type':'integer'}},required=['value'])))]))
    async with client() as http:
        async with http.stream(method,p['base_url']+path,headers=headers,**opts) as response:
            if response.status_code!=200:
                raise ValueError()
            raw=bytearray()
            async for chunk in response.aiter_bytes(32768):
                raw.extend(chunk)
                if len(raw)>2_000_000:
                    raise ValueError()
    obj=json.loads(raw)
    if discover:
        ids=list(dict.fromkeys(x.get('id') for x in obj['data'] if isinstance(x,dict) and
            isinstance(x.get('id'),str) and MODEL.fullmatch(x['id']) and x['id']!=key and not x['id'].lower().startswith('sk-')))
        if not ids:
            raise ValueError()
        return ids[:400]
    choice,=obj['choices']
    call,=choice['message']['tool_calls']
    fn=call['function']
    if not (choice['finish_reason']=='tool_calls' and call['type']=='function' and call['id'] and
            fn['name']=='check_sample' and json.loads(fn['arguments'])=={'value':37}):
        raise ValueError()
