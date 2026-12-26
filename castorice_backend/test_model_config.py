import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
import test_host_pairing as hp
from configuration import Configuration
from agent.service import Service
from agent.native_reviews import NativeReviews
from providers import modelbest


class SharedSettings(unittest.TestCase):
    server=hp.PairingTests.server
    configure=hp.PairingTests.configure
    discover=hp.PairingTests.discover
    pair=hp.PairingTests.pair
    review=hp.PairingTests.review
    start=hp.PairingTests.start
    revoke=hp.PairingTests.revoke
    def setUp(self):
        hp.PairingTests.setUp(self)

    def test_shared(self):
        config=Configuration(self.path.parent)
        svc=Service()
        svc.configuration=config
        decision=['once']
        cards=[]
        def show(window,card,stop):
            cards.append(card.summary)
            return decision[0],None
        svc.native_reviews=NativeReviews(self.path.parent,locate=lambda *args: SimpleNamespace(current=lambda:True),show=show)
        url=hp.ROOT+'/configuration'
        with patch('agent.md_bridge.Service',return_value=svc),self.server():
            _,first=self.pair('castorice-md')
            second,other=self.pair('castorice-other')
            self.assertIn(self.client.get(url).status_code,[401,403])
            read=lambda h:self.client.get(url,headers=h).raise_for_status().json()
            def post(data,h=first):
                return self.client.post(url,headers=h,json=data)
            a=read(first)
            self.assertEqual(a,read(other))
            data=dict(owner_window=123,revision=a['revision'],mode='modelbest',api_key='dummy-configuration-test',modelbest_model=modelbest.VISION[0])
            self.assertIn(post(data,{}).status_code,[401,403])
            self.assertEqual(post(dict(data,modelbest_model=modelbest.TEXT[0])).status_code,422)
            self.assertEqual(post(dict(data,base_url='https://invalid.invalid')).status_code,422)
            decision[0]='deny'
            self.assertEqual(post(data).status_code,403)
            self.assertEqual(a,read(first))
            decision[0]='once'
            b=post(data).raise_for_status().json()
            self.assertEqual(read(other),b)
            self.assertEqual(config.runtime('agent')['provider'],'modelbest')
            self.assertTrue(b['modelbest_ready'])
            self.assertNotIn(data['api_key'],str(b)+str(cards))
            self.assertNotIn('secret',str(b))
            self.assertEqual(post(data).status_code,409)
            c=post(dict(mode='offline',revision=b['revision'],owner_window=123),other).raise_for_status().json()
            self.assertEqual(c,read(first))
            self.assertEqual(c['mode'],'offline')
            self.assertEqual(config.connection('modelbest_cn')['api_key'],data['api_key'])
            selected=next(x for x in c["dashscope_models"] if x!=c["cloud_model"])
            request=dict(mode="cloud",cloud_model=selected,revision=c["revision"],owner_window=123,api_key="test-dashscope")
            self.assertEqual(post(dict(request,cloud_model="random-invalid")).status_code,422)
            rev=post(request).raise_for_status().json()["revision"]
            self.assertEqual(read(other)["cloud_model"],selected)
            from agent.planning import cloud_inference
            self.assertTrue(cloud_inference(config.runtime("agent")))
            self.assertEqual(config.runtime("agent")["model"],selected)
            self.assertEqual(Configuration(self.path.parent).runtime("agent")["model"],selected)
            post(dict(mode="hybrid",provider="dashscope",revision=rev,owner_window=123),other).raise_for_status()
            self.assertEqual(config.runtime("agent")["adaptive_cloud"]["model"],selected)
            self.assertEqual(read(first)["cloud_model"],selected)
            for pr,mode,key,collection in [('dashscope','cloud','cloud_model','dashscope_models'),('modelbest','modelbest','modelbest_model','text')]:
                v=read(first)
                args=dict(mode=mode,revision=v['revision'],owner_window=123,add_model=True,allow_points=pr=='modelbest')
                args[key]='Test-New-'+pr
                with patch.object(modelbest,'probe',return_value=False):
                    self.assertEqual(post(args).status_code,502)
                self.assertEqual(v,read(other))
                with patch.object(modelbest,'probe',return_value=True):
                    changed=post(args).raise_for_status().json()
                self.assertEqual(changed,read(other))
                self.assertIn(args[key],changed[collection])
                self.assertTrue(cloud_inference(Configuration(self.path.parent).runtime("agent")))
                if pr=='modelbest': self.assertTrue(changed['tools_verified'])
                remove=dict(mode=mode,owner_window=123,revision=changed['revision'],remove_provider=pr,remove_model=args[key])
                self.assertEqual(post(remove).status_code,422)
                remove['remove_model']=v[collection][-1]
                updated=post(remove).raise_for_status().json()
                self.assertNotIn(remove['remove_model'],updated[collection])
                self.assertNotIn(remove['remove_model'],Configuration(self.path.parent).models(pr))
            import asyncio,json,httpx
            from agent.engine import Turn,build_model
            from test_modelbest import collect,sse,event
            from agent import platform_catalog
            def respond(req):
                self.assertEqual(req.headers['Authorization'],'Bearer test-provider-key')
                if req.method=='GET':
                    return httpx.Response(200,json={'data':[{'id':'example-model'}]})
                params=json.loads(req.content)
                self.assertEqual(req.url.host,'service.example.com')
                if params['stream']:
                    return sse(event(dict(content='platform OK'),'stop'),dict(choices=[],usage=dict(prompt_tokens=6,completion_tokens=3)))
                if params['model']=='fail':
                    return httpx.Response(401)
                return httpx.Response(200,json={'choices':[dict(finish_reason='tool_calls',message=dict(tool_calls=[
                    dict(id='ok',type='function',function={'name':'check_sample','arguments':'{"value":37}'})]))]})
            original=read(first)
            args=dict(owner_window=123,mode='local',revision=original['revision'],platform_name='Example',
                      platform_url='https://service.example.com/v1',platform_action='discover',api_key='test-provider-key')
            decision[0]='deny'
            self.assertEqual(post(args).status_code,403)
            decision[0]='once'
            with patch.object(platform_catalog,'client',side_effect=lambda:httpx.AsyncClient(transport=httpx.MockTransport(respond))):
                self.assertEqual(post(args).raise_for_status().json()['discovered_models'],['example-model'])
                self.assertEqual(read(other),original)
                args.update(platform_action='save',platform_model='fail')
                self.assertEqual(post(args).status_code,502)
                self.assertEqual(read(other),original)
                args['platform_model']='example-model'
                added=post(args).raise_for_status().json()
                self.assertEqual(read(other),added)
                self.assertNotIn('test-provider-key',str(added)+str(cards)+str(config.public()))
                self.assertNotIn('platforms',config.public())
                self.assertEqual(post(args).status_code,409)
                identity=added['active_platform']
                route=Configuration(self.path.parent).runtime('agent')
                self.assertTrue(cloud_inference(route))
                self.assertEqual(route['model'],'example-model')
                events=asyncio.run(collect(Turn(build_model(route),'test')))
                self.assertEqual(events[-1].status,'completed',events)
                action=dict(platform_id=identity,mode='local',owner_window=123,revision=added['revision'])
                self.assertEqual(post(dict(action,platform_action='delete')).status_code,422)
                self.assertEqual(post(dict(action,platform_name='New',platform_action='save',
                     platform_url='https://new.example.com/v1',platform_model='x')).status_code,422)
                edit=dict(action,platform_action='save',platform_name='Updated',platform_url=args['platform_url'],platform_model='second')
                edited=post(edit,other).raise_for_status().json()
                self.assertEqual(read(first),edited)
                self.assertEqual(len(edited['platforms'][0]['models']),2)
                action.update(revision=edited['revision'])
                chosen=post(dict(action,platform_action='select',platform_model='example-model'),other).raise_for_status().json()
                self.assertEqual(config.runtime('agent')['model'],'example-model')
                local=post(dict(mode='local',owner_window=123,revision=chosen['revision'])).raise_for_status().json()
                self.assertEqual(config.runtime('agent')['provider'],'ollama')
                action.update(revision=local['revision'])
                disabled=post(dict(action,platform_action='disable')).raise_for_status().json()
                action.update(revision=disabled['revision'])
                self.assertEqual(post(dict(action,platform_action='select',platform_model='second')).status_code,422)
                post(dict(action,platform_action='delete')).raise_for_status()
                self.assertFalse(read(other)['platforms'])
            self.revoke(second).raise_for_status()
            self.assertEqual(self.client.get(url,headers=other).status_code,401)


@unittest.skipUnless(__import__("os").name=="nt","Windows fonts")
class ConfigGlassTest(unittest.TestCase):
    def test_card(self):
        import threading
        from agent.chat_window import ConfigSurface
        from agent.chat_paint import paint
        from agent.native_reviews import Card
        for theme in ("dark","light"):
            card=Card("更改全局 Agent 模型与 API","所有已授权应用后续的 Agent 请求将使用此配置。\n智能调度 · 面壁智能 · MiniCPM-V-4.7-35B-A3B\n对话和上下文可能发往云端并产生费用。","请求方  Castorice Studio  ·  配对 12345678",(),False,theme)
            surface=ConfigSurface(None,card,threading.Event())
            for scale in (1,1.5,2):
                width=round(430*scale)
                surface.view.fit(width,scale)
                image,hits=paint(surface.view,width,scale,theme)
                self.assertEqual(set(hits),{"close","approve","deny"})
                self.assertLess(image.getpixel((0,0))[3],30)
                self.assertLess(image.getpixel((width//2,round(10*scale)))[3],255)
                self.assertTrue(all(0<=x<r<=width and 0<=y<b<=image.height for x,y,r,b in hits.values()))
                if scale==1.5 and __import__("os").getenv("HUB_GLASS_SHOTS"):
                    image.save(Path(__import__("os").environ["HUB_GLASS_SHOTS"])/("config-"+theme+".png"))

class PlatformBoundary(unittest.IsolatedAsyncioTestCase):
    async def test_destinations(self):
        import httpx, asyncio, socket
        from agent.platform_catalog import PublicTransport, normalize
        from fastapi import HTTPException
        for address in ('http://api.example.com','https://user:pass@example.com','https://api.example.com/?key=x',
                        'https://api.example.com/../test','https://localhost','https://foo.local','https://api.example.com:8000'):
            with self.assertRaises(HTTPException):
                normalize(address)
        transport=PublicTransport()
        def request():
            return httpx.Request('GET','https://service.example.com/v1/models')
        try:
            for ip in ['127.0.0.1','10.0.0.2','169.254.169.254','::1']:
                with patch.object(asyncio.get_running_loop(),'getaddrinfo',return_value=[(socket.AF_INET,1,6,'',(ip,443))]):
                    with self.assertRaises(ValueError):
                        await transport.handle_async_request(request())
            with patch.object(asyncio.get_running_loop(),'getaddrinfo',return_value=[(socket.AF_INET,1,6,'',('8.8.8.8',443))]), patch.object(httpx.AsyncHTTPTransport,'handle_async_request') as send:
                await transport.handle_async_request(request())
                sent=send.call_args.args[0]
                self.assertEqual(sent.url.host,'8.8.8.8')
                self.assertEqual(sent.extensions['sni_hostname'],'service.example.com')
                self.assertEqual(sent.headers['host'],'service.example.com')
        finally:
            await transport.aclose()
