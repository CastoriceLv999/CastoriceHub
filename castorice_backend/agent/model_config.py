"""Versioned, paired Agent configuration. No credentials in responses or events."""
import asyncio
import copy
import re
import time
from types import SimpleNamespace
from typing import Literal

import httpx
from fastapi import Request, HTTPException
from fastapi.responses import JSONResponse
from pydantic import Field, SecretStr

from .md_protocol import StrictBody, read_body
from .pricing import MODEL_PRICES
from . import platform_catalog as platforms


class Change(StrictBody):
    platform_action: Literal['save','discover','select','delete','enable','disable','up','down','remove_model'] | None = None
    platform_id: str = Field(default='',max_length=40)
    platform_name: str = Field(default='',max_length=32)
    platform_url: str = Field(default='',max_length=200)
    platform_icon: Literal['cloud','star','spark','globe'] = 'cloud'
    platform_model: str = Field(default='',max_length=120)
    protocol: Literal['openai_chat'] = 'openai_chat'
    revision: int = Field(ge=0)
    mode: Literal['local', 'offline', 'hybrid', 'cloud', 'modelbest']
    provider: Literal['modelbest', 'dashscope'] | None = None
    local_model: str = Field(default='', max_length=160)
    cloud_model: str = Field(default='', max_length=120)
    modelbest_model: str = Field(default='', max_length=120)
    api_key: SecretStr | None = None
    allow_points: bool = False
    verify_tools: bool = False
    add_model: bool = False
    remove_model: str = Field(default='', max_length=120)
    remove_provider: Literal['modelbest','dashscope'] | None = None
    theme: Literal["dark","light"] = "dark"
    owner_window: int = Field(ge=0, le=2**53-1)


def reject(status, reason):
    raise HTTPException(status, {'code':reason})


def snapshot(config):
    from providers import modelbest
    with config.lock:
        v = config.value
        c = v['coordination']
        mb = config.connection('modelbest_cn')
        ds = config.connection(c['cloud_connection'])
        return dict(version=1, revision=v['revision'], platform_edit=True,
                    platforms=platforms.public(v), active_platform=v.get('active_platform',''),
                    mode='offline' if c['offline'] else c['mode'],
                    provider=c['hybrid_provider'] if c['hybrid_strategy']=='adaptive' else 'dashscope',
                    strategy=c['hybrid_strategy'],
                    local_model=v['modules']['agent']['model'],
                    modelbest_model=c['modelbest_model'], cloud_model=c['cloud_model'],
                    catalog_edit=True, vision=[x for x in config.models('modelbest') if x in modelbest.VISION],
                    text=[x for x in config.models('modelbest') if x not in modelbest.VISION], dashscope_models=config.models('dashscope'),
                    modelbest_ready=bool(mb['api_key']), dashscope_ready=bool(ds['api_key']),
                    tools_verified=config.function_verified(mb), allow_points=c['modelbest_allow_points'])


def prepare(config, body):
    from providers import modelbest
    from configuration import protect
    if config.value['revision'] != body.revision:
        reject(409,'config_changed')
    v = copy.deepcopy(config.value)
    c = v['coordination']
    if body.platform_action:
        return v,platforms.prepare(v,body)
    if any(k.startswith('platform_') or k=='protocol' for k in body.model_fields_set):
        reject(422,'invalid_platform')
    if body.remove_provider or body.remove_model:
        pr=body.remove_provider
        name=body.remove_model
        if not pr or name not in config.models(pr) or body.model_fields_set - {'revision','mode','owner_window','theme','remove_provider','remove_model'}:
            reject(422,'invalid_removal')
        current=c['modelbest_model' if pr=='modelbest' else 'cloud_model']
        if current==name:
            reject(422,'model_in_use')
        v.setdefault('model_catalog',{})[pr]=[x for x in config.models(pr) if x!=name]
        v['revision']+=1
        label='面壁' if pr=='modelbest' else '百炼'
        return v,f'从全部已授权应用的共享列表移除 {label} · {name}。不删除云端模型或密钥。'
    v.pop('active_platform',None)
    local = v['modules']['agent']
    if body.local_model:
        if not re.fullmatch(r'[\w./:+-]{1,160}',body.local_model):
            reject(422,'invalid_model')
        local['model'] = body.local_model
    if (body.mode=='hybrid') != bool(body.provider):
        reject(422,'invalid_mode')
    cloud = {'cloud':'dashscope','modelbest':'modelbest','hybrid':body.provider}.get(body.mode)
    c['offline'] = body.mode=='offline'
    c['mode'] = 'local' if c['offline'] else body.mode
    if body.mode=='hybrid':
        c.update(hybrid_strategy='adaptive', hybrid_provider=body.provider)
    key = body.api_key.get_secret_value() if body.api_key is not None else ''
    if body.api_key is not None and (not cloud or not re.fullmatch(r'[!-~]{1,4096}',key)):
        reject(422,'invalid_key')
    if (cloud!='modelbest' and (body.modelbest_model or body.allow_points)) or (body.verify_tools and not cloud):
        reject(422,'invalid_mode')
    if body.add_model:
        name=body.modelbest_model if cloud=='modelbest' else body.cloud_model
        if (not cloud or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:+/-]{0,119}',name)
                or '..' in name or '//' in name or name.lower().startswith(('sk-', 'bearer-'))
                or name in config.models(cloud) or len(config.models(cloud))>=64):
            reject(422,'invalid_new_model')
        v.setdefault('model_catalog',{})[cloud]=[name,*config.models(cloud)]
    if body.cloud_model and cloud!='dashscope':
        reject(422,'invalid_model')
    model = local['model']
    if cloud:
        if cloud=='modelbest':
            model=body.modelbest_model or c['modelbest_model']
            if (not body.add_model and model not in config.models('modelbest')) or model not in modelbest.VISION and not body.allow_points:
                reject(422,'confirm_model_cost')
            c.update(modelbest_model=model,modelbest_allow_points=model not in modelbest.VISION)
            target='modelbest_cn'
            address=modelbest.BASE
        else:
            model=body.cloud_model or c['cloud_model']
            if not body.add_model and model not in config.models('dashscope'):
                reject(422,'invalid_model')
            c['cloud_model']=model
            target=c['cloud_connection']
            address='https://dashscope.aliyuncs.com/compatible-mode/v1'
        dest=next((x for x in v['connections'] if x['id']==target),None)
        if not dest or dest['provider']!=cloud or dest['base_url'].rstrip('/')!=address:
            reject(422,'provider_unavailable')
        if key:
            dest['secret']=protect(key)
        elif not config.connection(target)['api_key']:
            reject(422,'missing_key')
    v['revision']+=1
    label={'offline':'完全离线','local':'本机 Ollama','hybrid':'智能调度','cloud':'纯云端','modelbest':'纯云端'}[body.mode]
    if cloud:
        label+=' · '+('面壁智能' if cloud=='modelbest' else '阿里云百炼')
    summary=f'所有已授权应用后续的 Agent 请求将使用此配置。\n{label} · {model}'
    if cloud:
        summary+='\n对话和上下文可能发往云端并产生费用。'
        if body.local_model:
            summary+='\n本机模型 · '+local['model']
    if key:
        summary+='\n将更新该服务的共享 API Key。'
    if body.add_model:
        summary+='\n将发送一次工具验证请求，可能产生费用。通过后加入共享列表并切换。'
    elif body.verify_tools:
        summary+='\n向所选服务发送工具验证请求，可能产生费用。'
    return v,summary


def mount_config(router, service, paired, pairings):
    def get_config():
        config=getattr(service,'configuration',None)
        if config is None:
            reject(503,'config_unavailable')
        return config

    def reply(config):
        return JSONResponse(snapshot(config), headers={'Cache-Control':'no-store'})

    @router.get('/api/v1/host/configuration')
    async def read(request: Request):
        paired(request)
        return reply(get_config())

    @router.post('/api/v1/host/configuration')
    async def save(request: Request):
        paired(request)
        body=await read_body(request,Change)
        state=paired(request)
        config=get_config()
        if 'origin' in request.headers or 'sec-fetch-site' in request.headers:
            reject(403,'native_review_required')
        def live():
            current=pairings.find(state['pairing_id'])
            return bool(current and current['generation']==state['generation'] and current['revision']==state['revision'])
        if not service.native_reviews:
            reject(403,'native_review_required')
        popup=await service.native_reviews.bind(request,body.owner_window,state,live)
        if not popup:
            reject(403,'native_review_required')
        with config.lock:
            candidate,summary=prepare(config,body)
        event=SimpleNamespace(tool='shared_model_config',theme=body.theme, arguments_summary=summary,targets=(),choices=('once','deny'))
        try:
            answer=await asyncio.wait_for(popup.ask(event),60)
        except TimeoutError:
            reject(408,'review_timeout')
        if not answer or answer[0]!='once' or not live() or await request.is_disconnected():
            reject(403,'config_denied')
        if body.platform_action in ('discover','save'):
            with config.lock:
                if config.value['revision']!=body.revision:
                    reject(409,'config_changed')
            try:
                models=await asyncio.wait_for(platforms.check(candidate,body),35)
            except (TimeoutError,ValueError,KeyError,TypeError,IndexError,AttributeError,OSError,httpx.HTTPError,RecursionError):
                reject(502,'platform_probe_failed')
            if body.platform_action=='discover':
                if not live() or await request.is_disconnected():
                    reject(403,'config_denied')
                with config.lock:
                    if config.value['revision']!=body.revision:
                        reject(409,'config_changed')
                    return JSONResponse(dict(snapshot(config),discovered_models=models),headers={'Cache-Control':'no-store'})
        verified=None
        if body.verify_tools or body.add_model:
            from providers import modelbest
            with config.lock:
                if config.value['revision']!=body.revision:
                    reject(409,'config_changed')
                ds=body.mode=='cloud' or body.provider=='dashscope'
                policy=candidate['coordination']
                route=config.connection(policy['cloud_connection'] if ds else 'modelbest_cn')
                if body.api_key:
                    route['api_key']=body.api_key.get_secret_value()
                route.update(model=policy['cloud_model' if ds else 'modelbest_model'],allow_points=body.allow_points, catalog_verified=True)
                stamp=None if ds else config.mb_signature(route)
            try:
                verified=await asyncio.wait_for(modelbest.probe(route),30)
            except (TimeoutError,ValueError,httpx.HTTPError):
                reject(502,'probe_failed')
            if not verified:
                reject(502,'probe_failed')
        if await request.is_disconnected() or not live():
            reject(403,'config_denied')
        with config.lock:
            if config.value['revision']!=body.revision:
                reject(409,'config_changed')
            if len(JSONResponse(platforms.public(candidate)).body)>46000:
                reject(422,'catalog_full')
            config._write(candidate)
            if verified and config.mb_signature()==stamp:
                config._mb_verified=(stamp,time.monotonic()+modelbest.PROBE_TTL)
            return reply(config)
