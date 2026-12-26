"""Loopback integration tests. All desktop, execution, installation and MCP effects are recorded fakes."""
import asyncio
import json
import sys
from pathlib import Path
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, Mock, patch

import isolated_data  # noqa: F401
import test_custom_mcp as custom
import test_host_pairing as hp
import test_md_bridge as md
from agent.custom_mcp import CustomServices
from agent.desktop import desktop_tools
from agent.embedded_browser import default_browser_tool
from agent.local_code import host_code_tool
from agent.mcp_install import Installer
from agent.mcp_setup import plan_setup
from agent.mcp_tools import mcp_tools
from agent.windows_apps import catalog_target
from configuration import Configuration

from test_agent_engine import answer, call
from test_host_protocol import stream
from test_mcp_bridge import FakeServer
from test_mcp_install import isolated_hub
from test_routing import selection
from test_tool_catalog import fake_local


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
try:
    from host_client import HostClient
finally:
    sys.path.pop(0)


class DispatchTests(unittest.TestCase):
    server = md.MDTests.server
    configure = md.MDTests.configure
    discover = hp.PairingTests.discover
    start = hp.PairingTests.start
    review = hp.PairingTests.review
    pair = hp.PairingTests.pair
    revoke = hp.PairingTests.revoke
    body = hp.PairingTests.body

    def setUp(self):
        hp.PairingTests.setUp(self)
        root = self.path.parent
        self.apps, self.sent = [], []
        self.allow = Mock(return_value=True)
        self.remember = Mock(return_value=True)
        self.run = AsyncMock()
        desktop = desktop_tools(lambda: (), catalog=lambda: self.apps, dispatch=self.sent.append,
                                allowed=self.allow, grant=self.remember)
        host = replace(host_code_tool(workspace=root), handler=self.run, detected=lambda: ('python', 'java'))
        self.hub = isolated_hub(root)
        self.cfg = Configuration(root)
        self.installer = Installer(self.hub, lambda: True)
        self.service = custom.Service()
        self.aux = CustomServices(self.cfg, self.service.connect, installer=self.installer)
        self.enterContext(patch.object(md, 'BUILTIN_TOOLS', [
            *md.BUILTIN_TOOLS, *desktop, host, default_browser_tool(self.sent.append), *mcp_tools(self.hub)]))
        self.select = Mock(return_value=selection('mcp_displays'))
        router = md.agent_router
        self.enterContext(patch.object(md, 'agent_router', lambda *a, **kw: router(
            *a, **kw, setup=lambda r, result: plan_setup(self.aux, r, result),
            custom_tools=self.aux.tools, routing_transport=fake_local(self.select))))

    def app(self, filename):
        path = self.path.parent / filename
        path.touch()
        self.apps.append(catalog_target(dict(name='Demo', path=str(path))))

    def caps(self, auth):
        return self.client.get(md.CAPS, headers=auth).raise_for_status().json()

    def send(self, auth, body, decision):
        seen = []
        with self.client.stream('POST', md.TURNS, headers=auth, json=body) as response:
            for event in stream(response):
                seen.append(event)
                self.assertNotEqual(event['type'], 'approval.required')
                if event['type'] == 'step.progress' and event.get('review_at') == 'hub':
                    url = hp.CLIENTS + '/reviews'
                    row, = self.client.get(url, headers=self.ui).raise_for_status().json()['reviews']
                    self.assertEqual(row['request_id'], body['request_id'])
                    self.assertEqual(self.client.get(hp.CLIENTS + '/count', headers=self.ui).json()['reviews'], 1)
                    self.assertEqual(self.client.get(url, headers=auth).status_code, 403)
                    notice, = self.client.get(hp.ROOT + '/service', headers=auth).json()['reviews']
                    self.assertEqual(notice['request_id'], body['request_id'])
                    self.assertEqual(notice['tool'], row['tool'])
                    self.assertNotIn('approval_id', notice)
                    self.assertNotIn('summary', notice)
                    path = md.TURNS + '/' + row['request_id']
                    self.assertNotIn(row['approval_id'], self.client.get(path, headers=auth).text)
                    self.assertEqual(self.client.post(path + '/approvals/' + row['approval_id'], headers=auth,
                                                      json=dict(approved=True)).status_code, 403)
                    review = url + '/' + row['request_id'] + '/' + row['approval_id']
                    payload = decision(row, review)
                    if payload is not None:
                        self.client.post(review, headers=self.ui, json=payload).raise_for_status()
                        self.assertEqual(self.client.post(review, headers=self.ui, json=payload).status_code, 409)
        self.assertEqual(self.client.get(hp.CLIENTS + '/reviews', headers=self.ui).json()['reviews'], [])
        self.assertEqual(seen[-1]['type'], 'message.end')
        return seen

    def enable_popup(self, decide):
        from agent.service import Service
        from agent.native_reviews import NativeReviews
        service = Service()
        self.window = Mock()
        self.window.current.return_value = True
        self.locate = Mock(return_value=self.window)
        service.native_reviews = NativeReviews(self.path.parent, self.locate, decide)
        self.enterContext(patch('agent.md_bridge.Service', return_value=service))
        self.app('Genshin.exe')
        self.apps[0] = replace(self.apps[0], name='云·原神')
        return service.native_reviews

    def popup_turn(self, auth, **opts):
        body = dict(self.auto_request(auth), **opts)
        with self.client.stream('POST', md.TURNS, headers=auth, json=body) as response:
            events = list(stream(response))
        self.assertFalse(any(e['type']=='approval.required' for e in events))
        return events

    def chat_setup(self):
        import threading

        self.dialog = Mock(return_value=('deny', None))
        self.reviewer = self.enable_popup(self.dialog)
        self.reviewer.same_peer = AsyncMock(return_value=True)
        self.release_card = threading.Event()
        self.ready_card = threading.Event()

        def render(slot):
            self.slot = slot
            self.ready_card.set()
            for _ in range(500):
                if slot.stop.is_set():
                    return None
                if self.release_card.wait(0.01):
                    epoch, _ = slot.snapshot()
                    slot.report(epoch, 'visible', slot.height)
                    if slot.committed is None:
                        slot.commit(epoch, self.choice)
                    return slot.committed
            return None

        self.reviewer.render_chat = render

    def chat_turn(self, auth, choice, verify=None):
        self.release_card.clear()
        self.ready_card.clear()
        self.choice = choice
        body = dict(self.auto_request(auth), review_surface='chat', owner_window=311)
        seen = []
        url = None
        with self.client.stream('POST', hp.ROOT + '/turns', headers=auth, json=body) as response:
            response.raise_for_status()
            for event in stream(response):
                seen.append(event)
                self.assertNotEqual(event['type'], 'approval.required')
                if event.get('review_surface') != 'chat':
                    continue
                self.assertIsNone(url)
                self.assertTrue(self.ready_card.wait(2))
                self.assertEqual((event['type'], event['review_at']), ('step.progress', 'hub'))
                self.assertNotIn('approval_id', event)
                self.assertNotIn('Genshin.exe', str(event))
                self.assertEqual(event['review_height_dip'], self.slot.height)
                url = hp.ROOT + '/turns/' + body['request_id'] + '/reviews/' + event['review_ref'] + '/layout'
                layout = dict(
                    seq=1,
                    step_id=event['step_id'],
                    visible=True,
                    scale=1.25,
                    slot=dict(x=1, y=1, width=500, height=500),
                    viewport=dict(x=0, y=0, width=600, height=600),
                )
                if verify:
                    verify(body, url, layout)
                if choice:
                    self.client.post(url, headers=auth, json=layout).raise_for_status()
                    self.release_card.set()
        self.dialog.assert_not_called()
        if url:
            self.assertTrue(self.slot.stop.wait(2))
            self.assertEqual(self.client.post(url, headers=auth, json=layout).status_code, 409)
        self.assertEqual(bool(url), choice is not False, seen)
        return seen

    def test_chat_review_permissions_and_revoke(self):
        self.chat_setup()
        with self.server() as client:
            link, auth = self.pair('castorice-md', 'launch_app', 'allow_common_defaults')
            self.assertEqual(self.caps(auth)['dispatch']['chat_review'], 1)
            self.chat_turn(auth, ('once', None))
            self.assertFalse(self.reviewer.saved.records)
            old = self.slot.ref
            self.chat_turn(auth, ('always', None))
            self.assertNotEqual(old, self.slot.ref)
            (saved,) = client.get(hp.CLIENTS + '/reviews', headers=self.ui).json()['remembered_apps']
            self.chat_turn(auth, False)
            self.assertEqual(len(self.sent), 3)
            forget = hp.CLIENTS + '/' + link.pairing_id + '/launches/' + saved['id'] + '/revoke'
            client.post(forget, headers=self.ui).raise_for_status()
            events = self.chat_turn(auth, ('deny', None))
            self.assertEqual(len(self.sent), 3)
            self.assertIn('declined', str(events))
            self.assertFalse(self.fake.requests)

    def test_chat_review_binding(self):
        self.chat_setup()
        with self.server() as client:
            _, auth = self.pair('castorice-md')
            _, other = self.pair('other-app')
            body = dict(self.auto_request(auth), review_surface='chat')
            self.assertEqual(client.post(md.TURNS, headers=auth, json=body).status_code, 409)

            def verify(body, url, layout):
                def status(headers=auth, **opts):
                    return client.post(url, headers=headers, json=dict(layout, **opts)).status_code

                self.assertEqual(status(other), 409)
                self.assertEqual(status(approved=True), 422)
                self.assertEqual(status(step_id='wrong'), 409)
                self.reviewer.same_peer.return_value = False
                self.assertEqual(status(), 403)
                self.reviewer.same_peer.return_value = True
                self.assertEqual(status(visible=False), 200)
                self.assertEqual(status(), 409)
                layout['seq'] = 2

            self.chat_turn(auth, ('once', None), verify)
            self.assertEqual(len(self.sent), 1)
            self.assertEqual(self.caps(auth)['tools'], [])
            self.assertFalse(self.reviewer.saved.records)

    def test_chat_web_first_and_multiple_targets(self):
        self.chat_setup()
        with self.server() as client:
            _, auth = self.pair('castorice-md', 'launch_app', 'allow_common_defaults')

            def verify(body, url, layout):
                (row,) = client.get(hp.CLIENTS + '/reviews', headers=self.ui).json()['reviews']
                endpoint = hp.CLIENTS + '/reviews/' + row['request_id'] + '/' + row['approval_id']
                self.assertNotIn(row['approval_id'], url)
                client.post(endpoint, headers=self.ui, json={'approved': True}).raise_for_status()
                self.assertTrue(self.slot.stop.wait(2))
                self.assertEqual(
                    client.post(endpoint, headers=self.ui, json={'approved': True}).status_code, 409
                )

            self.chat_turn(auth, None, verify)
            self.assertEqual(len(self.sent), 1)
            self.app('Other.exe')
            self.apps[1] = replace(self.apps[1], name='云·原神')
            self.chat_turn(auth, ('once', 1))
            self.assertFalse(self.slot.remember)
            self.assertEqual(len(self.sent), 2)
            self.assertEqual(self.sent[-1].location, self.slot.targets[1][1])

    def test_chat_cancel_disconnect_revoke(self):
        self.chat_setup()
        with self.server() as client:
            link, auth = self.pair('castorice-md', 'launch_app', 'allow_common_defaults')
            for reason in ('cancel', 'disconnect', 'revoke'):
                self.ready_card.clear()
                body = dict(self.auto_request(auth), review_surface='chat', owner_window=311)
                with client.stream('POST', md.TURNS, headers=auth, json=body) as response:
                    events = stream(response)
                    next(e for e in events if e.get('review_surface') == 'chat')
                    self.assertTrue(self.ready_card.wait(3))
                    if reason == 'revoke':
                        self.revoke(link).raise_for_status()
                    if reason == 'cancel':
                        client.post(
                            hp.ROOT + '/turns/' + body['request_id'] + '/cancel', headers=auth, json={}
                        ).raise_for_status()
                    if reason != 'disconnect':
                        self.assertEqual(list(events)[-1]['status'], 'cancelled')
                self.assertTrue(self.slot.stop.wait(3))
                self.assertFalse(self.slot.commit(self.slot.epoch, ('always', None)))
            self.assertFalse(self.sent)
            self.dialog.assert_not_called()
            self.assertFalse(self.reviewer.saved.records)

    def test_chat_render_failure_never_falls_back_or_executes(self):
        self.chat_setup()
        with self.server():
            _, auth = self.pair('castorice-md', 'launch_app', 'allow_common_defaults')
            self.reviewer.render_chat = Mock(side_effect=OSError('test renderer unavailable'))
            events = self.popup_turn(auth, review_surface='chat', owner_window=311)
            self.assertIn('审批卡未能显示', str(events))
            self.assertIn('declined', str(events))
            self.assertFalse(self.sent)
            self.dialog.assert_not_called()

    def test_chat_native_commit_wins_during_close(self):
        self.chat_setup()
        with self.server() as client:
            _, auth = self.pair('castorice-md', 'launch_app', 'allow_common_defaults')

            def verify(body, url, layout):
                client.post(url, headers=auth, json=layout).raise_for_status()
                self.slot.report(self.slot.epoch, 'visible', self.slot.height)
                self.assertTrue(self.slot.commit(self.slot.epoch, ('deny', None)))
                (row,) = client.get(hp.CLIENTS + '/reviews', headers=self.ui).json()['reviews']
                endpoint = hp.CLIENTS + '/reviews/' + row['request_id'] + '/' + row['approval_id']
                self.assertEqual(
                    client.post(endpoint, headers=self.ui, json={'approved': True}).status_code, 409
                )
                self.release_card.set()

            self.choice = ('deny', None)
            self.chat_turn(auth, None, verify)
            self.assertFalse(self.sent)

    def test_popup_target_memory_and_revoke(self):
        choices = Mock(side_effect=[('always', None), ('deny', None)])
        manager = self.enable_popup(choices)
        with self.server() as client:
            link, auth = self.pair('castorice-md', 'launch_app', 'allow_common_defaults')
            self.assertEqual(self.caps(auth)['dispatch']['native_review'], 1)
            events = self.popup_turn(auth, owner_window=311)
            self.assertEqual(len(self.sent),1,events)
            self.assertEqual(self.locate.call_args.args[2],311)
            card=choices.call_args.args[1]
            self.assertTrue(card.remember)
            self.assertIn('云·原神',card.summary)
            self.assertIn('Castorice Studio',card.footer)
            self.assertEqual(choices.call_count,1)
            self.assertNotIn('Genshin.exe',str(events))
            url=hp.CLIENTS+'/reviews'
            saved,=client.get(url,headers=self.ui).json()['remembered_apps']
            self.assertEqual(saved['pairing_id'],link.pairing_id)
            from agent.native_reviews import LaunchApprovals
            manager.saved=LaunchApprovals(self.path.parent)
            self.popup_turn(auth)
            self.assertEqual(len(self.sent),2)
            self.assertEqual(choices.call_count,1)
            forget=hp.CLIENTS+'/'+link.pairing_id+'/launches/'+saved['id']+'/revoke'
            self.assertEqual(client.post(forget,headers=auth).status_code,403)
            client.post(forget,headers=self.ui).raise_for_status()
            self.popup_turn(auth)
            self.assertEqual(len(self.sent),2)
            self.assertEqual(choices.call_count,2)
            self.assertFalse(self.fake.requests)

    def test_popup_missing_permission_is_one_decision_no_global_grant(self):
        choices=Mock(side_effect=[('once',None),('deny',None),None])
        manager=self.enable_popup(choices)
        with self.server() as client:
            _,auth=self.pair('castorice-md')
            for decision in ['completed','declined','declined']:
                events=self.popup_turn(auth)
                ends=[e['status'] for e in events if e['type']=='step.end']
                self.assertEqual(ends,[decision],events)
                self.assertEqual(len(self.sent),1)
                self.assertIn('尚无本轮启动权限',choices.call_args.args[1].summary)
                self.assertEqual(self.caps(auth)['tools'],[])
                self.assertFalse(client.get(hp.CLIENTS+'/reviews',headers=self.ui).json()['suggestions'])
            self.assertEqual(choices.call_count,3)
            self.assertFalse(self.fake.requests)
            self.assertFalse(manager.saved.records)

    def test_popup_changed_target_and_different_pairing_do_not_reuse(self):
        choices=Mock(side_effect=[('always',None),('deny',None),('deny',None)])
        manager=self.enable_popup(choices)
        with self.server() as client:
            link,auth=self.pair('castorice-md')
            _,other=self.pair('other-app')
            self.popup_turn(auth)
            self.popup_turn(other)
            self.assertEqual(len(self.sent),1)
            path=self.path.parent/'Genshin.exe'
            path.write_bytes(b'new executable fixture')
            self.apps[0]=catalog_target(dict(name='云·原神',path=str(path)))
            self.popup_turn(auth)
            self.assertEqual(len(self.sent),1)
            self.assertEqual(choices.call_count,3)
            self.revoke(link).raise_for_status()
            self.assertFalse(manager.saved.records)

    def test_popup_scope_must_be_implicit_or_granted_and_window_live(self):
        def gone(window,card,stop):
            window.current.return_value=False
            return 'always',None
        dialog=Mock(side_effect=gone)
        manager=self.enable_popup(dialog)
        with self.server() as client:
            _,auth=self.pair('castorice-md')
            for change in (dict(tools=[]),dict(dispatch='explicit'),
                           dict(context=[dict(id='ctx',title='a',text='打开软件')])):
                self.fake.responses=[answer('no tools')]
                self.popup_turn(auth,**change)
            dialog.assert_not_called()
            self.popup_turn(auth)
            self.assertFalse(self.sent)
            self.assertFalse(manager.saved.records)
            self.locate.return_value=None
            self.assertIn('permission_required',str(self.popup_turn(auth)))
            self.assertEqual(dialog.call_count,1)

    def test_explicit_granted_launch_still_uses_target_card(self):
        dialog=Mock(return_value=('once',None))
        self.enable_popup(dialog)
        with self.server():
            _,auth=self.pair('castorice-md','launch_app')
            self.popup_turn(auth,dispatch='explicit',tools=['launch_app'])
            dialog.assert_called_once()
            self.assertTrue(dialog.call_args.args[1].remember)
            self.assertEqual(self.sent,self.apps)
            self.assertFalse(self.fake.requests)

    def test_popup_closes_on_revocation(self):
        import threading
        started, stopped=threading.Event(),threading.Event()
        def wait(window,card,stop):
            started.set()
            if stop.wait(5):
                stopped.set()
            return 'always',None
        manager=self.enable_popup(wait)
        with self.server() as client:
            link,auth=self.pair('castorice-md','launch_app','allow_common_defaults')
            with client.stream('POST',md.TURNS,headers=auth,json=self.auto_request(auth)) as response:
                events=stream(response)
                next(e for e in events if e.get('review_at')=='hub')
                self.assertTrue(started.wait(3))
                self.revoke(link).raise_for_status()
                self.assertEqual(list(events)[-1]['status'],'cancelled')
                self.assertTrue(stopped.wait(3))
            self.assertFalse(self.sent)
            self.assertFalse(manager.saved.records)

    def auto_request(self, auth, prompt='帮我打开桌面的云原神'):
        data = dict(self.body(auth, prompt), dispatch='auto')
        data.pop('tools')
        return data

    def test_md_declined_web_does_not_try_another_tool(self):
        from agent.web_search import hybrid_web_search
        self.route['offline'] = False
        web = hybrid_web_search(lambda: self.fail('unexpected cloud'))
        registry = [web if t.name == 'web_search' else t for t in md.BUILTIN_TOOLS]
        with patch.object(md, 'BUILTIN_TOOLS', registry), self.server() as c:
            _, auth = self.pair('castorice-md', 'web_search', 'search_apps')
            req = self.body(auth, '帮我把主题背景替换成夏天')
            req.update(dispatch='explicit', tools=['web_search', 'search_apps'])
            self.fake.responses = [call('s', {'query': 'summer'}, 'web_search'),
                                   call('other', {'name': 'wallpaper'}, 'search_apps')]
            with c.stream('POST', md.TURNS, headers=auth, json=req) as response:
                events = stream(response)
                approval = next(e for e in events if e['type'] == 'approval.required')
                self.assertEqual(approval['tool'], 'web_search')
                path = md.TURNS + '/' + req['request_id']
                c.post(path + '/approvals/' + approval['approval_id'], headers=auth,
                       json={'approved': False}).raise_for_status()
                rest = list(events)
                self.assertEqual(rest[-1]['status'], 'cancelled')
                self.assertNotIn('search_apps', str(rest))
                self.assertEqual(len(self.fake.requests), 1)

    def test_auto_common_desktop_requires_real_approval_once(self):
        self.app('Genshin.exe')
        self.apps[0] = replace(self.apps[0], name='云·原神')
        with self.server() as c:
            _, auth = self.pair('castorice-md', 'allow_common_defaults', 'launch_app', 'search_apps')
            cap = self.caps(auth)['dispatch']
            self.assertTrue(cap['common_defaults'])
            self.assertNotIn('allow_common_defaults',cap['auto_tools'])
            self.assertEqual(set(cap['common_tools']),{'launch_app','search_apps'})
            for yes in (False, True):
                body=self.auto_request(auth)
                cards=[]
                def decide(row,url):
                    cards.append(row['tool'])
                    self.assertEqual(self.sent,[])
                    self.assertIn('云·原神',row['summary'])
                    return dict(approved=yes)
                events=self.send(auth,body,decide)
                self.assertEqual(cards,['launch_app'],events)
                self.assertEqual(len(self.sent),int(yes))
                self.assertEqual(c.post(md.TURNS,headers=auth,json=body).status_code,409)
            self.assertFalse(self.allow.called)
            self.assertFalse(self.remember.called)
            self.assertFalse(self.fake.requests)

    def test_permission_prompt_then_grant_requires_fresh_turn(self):
        with self.server() as c:
            link, auth=self.pair('demo')
            body=self.auto_request(auth)
            events=self.send(auth,body,lambda *_: self.fail('no tool may run'))
            result=next(x['output'] for x in events if x['type']=='step.end')
            self.assertEqual(result['reason'],'permission_required')
            self.assertEqual(result['tools'],['launch_app'])
            self.assertFalse(self.fake.requests)
            path=hp.CLIENTS+'/reviews'
            def pending():
                return c.get(path,headers=self.ui).raise_for_status().json()['suggestions']
            self.assertEqual(pending(),[dict(pairing_id=link.pairing_id,revision=1,tools=['launch_app'])])
            self.assertNotIn('云原神',str(pending()))
            dismiss=hp.CLIENTS+'/'+link.pairing_id+'/dismiss'
            self.assertEqual(c.post(dismiss,headers=auth).status_code,403)
            c.post(dismiss,headers=self.ui).raise_for_status()
            self.assertFalse(pending())
            self.send(auth,self.auto_request(auth),lambda *_: self.fail('unexpected approval'))
            self.assertTrue(pending())
            c.put(hp.CLIENTS+'/'+link.pairing_id,headers=self.ui,json=dict(revision=1,tools=['launch_app'])).raise_for_status()
            self.assertFalse(pending())
            self.assertEqual(c.post(md.TURNS,headers=auth,json=body).status_code,409)
            next_turn=self.auto_request(auth)
            events=self.send(auth,next_turn,lambda *_: self.fail('not opted in'))
            self.assertIn('not_selected',str(events))
            self.assertFalse(self.sent or self.fake.requests)

    def test_default_profile_preserves_explicit_empty_scope_and_excerpts(self):
        with self.server():
            _,auth=self.pair('md-limited','launch_app','allow_common_defaults')
            for kw in [dict(tools=[]),dict(dispatch='explicit'),dict(dispatch='explicit',tools=[]),
                       dict(context=[dict(id='doc',title='test',text='open')])]:
                self.fake.responses=[answer('ok')]
                self.fake.requests.clear()
                events=self.send(auth,dict(self.auto_request(auth),**kw),lambda *_: self.fail('unexpected approval'))
                self.assertEqual(events[-1]['status'],'completed',events)
                self.assertFalse(self.fake.requests[0]['body'].get('tools'))
                self.assertNotIn('tool_access',str(events))
            self.assertFalse(self.sent)

    def test_defaults_never_include_other_grants_or_cross_pairings(self):
        with self.server() as c:
            _, a=self.pair('alpha','launch_app','close_app','run_host_code','allow_common_defaults')
            _, b=self.pair('beta','search_apps')
            self.assertEqual(self.caps(a)['dispatch']['common_tools'],['launch_app'])
            self.assertFalse(self.caps(b)['dispatch']['common_defaults'])
            for auth,q,why in [(a,'退出微信','not_selected'),(b,'帮我打开桌面的云原神','permission_required')]:
                events=self.send(auth,self.auto_request(auth,q),lambda *_: self.fail('no access'))
                self.assertIn(why,str(events))
            self.assertFalse(self.fake.requests)
            self.assertFalse(self.sent)
            self.assertEqual(c.get(hp.CLIENTS+'/reviews',headers=self.ui).json()['suggestions'][0]['tools'],['launch_app'])

    def test_legacy_and_ungranted_actions_are_denied(self):
        with self.server() as client:
            self.assertEqual(self.configure('launch_app').status_code, 422)
            self.configure().raise_for_status()
            self.assertNotIn('dispatch', self.caps(self.headers))
            old = dict(self.body(self.headers), dispatch='auto')
            self.assertEqual(client.post(md.TURNS, json=old, headers=self.headers).status_code, 403)
            _, auth = self.pair('first', 'launch_app', 'run_host_code')
            self.assertEqual(set(self.caps(auth)['dispatch']['auto_tools']), {'launch_app', 'run_host_code'})
            _, guest = self.pair('second')
            self.assertEqual(self.caps(guest)['dispatch']['auto_tools'], [])
            body = dict(self.body(guest), dispatch='auto', tools=['launch_app'])
            self.assertEqual(client.post(md.TURNS, headers=guest, json=body).status_code, 403)
            for change in [dict(tools=['run_host_code', 'launch_app']),
                           dict(tools=['launch_app'], context=[dict(id='x', title='Doc', text='Launch app')])]:
                self.assertEqual(client.post(md.TURNS, headers=auth, json=dict(self.body(auth), **change)).status_code, 400)
            self.assertFalse(self.fake.requests)

    def test_launch_never_inherits_remembered_grants_and_replay_is_blocked(self):
        self.app('One.exe')
        self.fake.responses = [call('a', {'name': 'Demo'}, 'launch_app'), answer('ok')]
        with self.server() as client:
            link, auth = self.pair('demo', 'launch_app', 'search_apps')
            body = dict(self.body(auth, '打开Demo'), dispatch='auto', tools=['launch_app'])
            def approve(row, url):
                self.assertEqual(row['pairing_id'], link.pairing_id)
                self.assertEqual(row['tool'], 'launch_app')
                self.assertFalse(self.sent)
                self.assertEqual(client.post(url, headers=self.ui, json=dict(approved=True, scope='always')).status_code, 422)
                return dict(approved=True)
            self.assertEqual(self.send(auth, body, approve)[-1]['status'], 'completed')
            self.assertEqual(client.post(md.TURNS, json=body, headers=auth).status_code, 409)
            self.assertEqual(self.sent, self.apps)
            self.assertEqual([t['name'] for t in self.fake.requests[0]['body']['tools']], ['launch_app'])
            self.allow.assert_not_called()
            self.remember.assert_not_called()

    def test_target_selection_and_revocation(self):
        self.app('One.exe')
        self.app('Two.exe')
        with self.server() as client:
            link, auth = self.pair('demo', 'launch_app')
            def choose(row, url):
                self.assertEqual(len(row['targets']), 2)
                self.assertEqual(client.post(url, headers=self.ui, json=dict(approved=True)).status_code, 422)
                return dict(approved=True, target_index=1)
            def revoke(row, url):
                self.revoke(link).raise_for_status()
                self.assertEqual(client.post(url, headers=self.ui, json=dict(approved=True, target_index=0)).status_code, 409)
            for handler in (choose, revoke):
                self.fake.responses = [call('a', {'name': 'Demo'}, 'launch_app'), answer('ok')]
                body = dict(self.body(auth, '打开Demo'), tools=['launch_app'])
                self.send(auth, body, handler)
            self.assertEqual(self.sent, self.apps[1:])

    def test_code_preview_declined_without_execution(self):
        code = '# ' + 'x' * 900 + '\nprint(123)'
        self.fake.responses = [call('a', {'code': code}, 'run_host_code'), answer('declined')]
        with self.server():
            _, auth = self.pair('demo', 'run_host_code')
            body = dict(self.body(auth, '编写并运行 Python 代码'), tools=['run_host_code'])
            rows = []
            self.send(auth, body, lambda row, url: rows.append(row) or dict(approved=False))
            self.assertIn(code, rows[0]['summary'])
            body = dict(self.body(auth, '帮我写一段JAVA代码并运行'), dispatch='auto', tools=['run_host_code'])
            self.fake.responses = [call('b', {'code': 'class Demo {}'}, 'run_host_code'), answer('declined')]
            self.send(auth, body, lambda row, url: rows.append(row) or dict(approved=False))
            self.assertEqual(len(rows), 2)
            self.assertIn('java', rows[1]['summary'].lower())
            self.run.assert_not_awaited()

    def test_custom_method_bound_to_configuration_and_explicit_only(self):
        row = asyncio.run(self.aux.discover(custom.URL))[0]
        profile = custom.profile(row)
        self.cfg.save(dict(self.cfg.public(), mcp_custom=[profile]))
        with self.server() as client:
            catalog = client.get(hp.CLIENTS + '/catalog', headers=self.ui).raise_for_status().json()['tools']
            name, = [t['name'] for t in catalog if t['name'].startswith('ext_')]
            _, auth = self.pair('demo', name)
            self.assertEqual(self.caps(auth)['tools'], [name])
            self.assertNotIn(name, self.caps(auth)['dispatch']['auto_tools'])
            self.fake.responses = [call('ext', {'value': 17}, name), answer('done')]
            def approve(row, url):
                self.assertIn(custom.URL, row['summary'])
                self.assertFalse(self.service.calls)
                return dict(approved=True)
            self.send(auth, dict(self.body(auth, 'sum'), tools=[name]), approve)
            self.assertEqual(self.service.calls, [('sum', {'value': 17})])
            self.cfg.save(dict(self.cfg.public(), mcp_custom=[dict(profile, url='http://127.0.0.1:9002/mcp')]))
            self.assertEqual(self.caps(auth)['tools'], [])

    def test_install_then_run_only_scoped_method(self):
        self.route['routing'] = dict(enabled=True, mcp=True)
        server = FakeServer('windows')
        server.output = '1920x1080'
        install = self.enterContext(patch.object(self.installer, '_install', AsyncMock()))
        self.enterContext(patch('agent.mcp_install.prerequisite', return_value=''))
        self.enterContext(patch('agent.mcp_setup.prerequisite', return_value=''))
        self.enterContext(patch('agent.mcp_install.server_at', return_value=server))
        with self.server():
            for permission in (False, True):
                grants = ['mcp_displays'] + (['allow_mcp_setup'] if permission else [])
                _, auth = self.pair('app-' + str(permission).lower(), *grants)
                dispatch = self.caps(auth)['dispatch']
                self.assertEqual(dispatch['auto_tools'], ['mcp_displays'])
                self.assertEqual(dispatch['mcp_setup'], permission)
                body = dict(self.body(auth, '查看我的显示器分辨率'), dispatch='auto', tools=['mcp_displays'])
                self.fake.responses = [call('op', {}, 'mcp_displays'), answer('done')]
                approvals = []
                events = self.send(auth, body, lambda row, url: approvals.append(row['tool']) or dict(approved=True))
                if permission:
                    self.assertEqual(approvals, ['mcp_install', 'mcp_displays'], events)
                    self.assertEqual(server.calls, [('DisplayInventory', {})])
                    install.assert_awaited_once()
                else:
                    self.assertFalse(approvals)
                    self.assertFalse(server.calls)
                    install.assert_not_called()

    def test_route_change_during_hub_approval_cancels_instead_of_launching(self):
        self.app('Demo.exe')
        self.fake.responses = [call('a', {'name': 'Demo'}, 'launch_app'), answer('ok')]
        with self.server() as client:
            _, auth = self.pair('demo', 'launch_app', 'run_host_code', 'open_url')
            body = dict(self.body(auth, '打开Demo'), tools=['launch_app'])
            def change(row, url):
                self.route['model'] = 'other-local-model'
                self.assertEqual(client.post(url, headers=self.ui, json=dict(approved=True)).status_code, 409)
            events = self.send(auth, body, change)
            self.assertEqual(events[-1]['status'], 'cancelled')
            self.assertFalse(self.sent)
            self.route['offline'] = True
            self.assertEqual(self.caps(auth)['tools'], ['launch_app'])
            self.route = dict(provider='dashscope', api_key='offline-test-key', model='qwen4-35b-a3b')
            self.assertEqual(self.caps(auth)['tools'], [])
            self.assertFalse(self.caps(auth)['dispatch']['languages'])

    def test_visible_host_browser_supersedes_default_and_executes_once(self):
        url = 'https://example.org/'
        observed = []
        def opened(args):
            observed.append(args['url'])
            return dict(url=args['url'], visible=True)
        self.fake.responses = [call('navigate', {'url': url}, 'host_browser_open'), answer('Opened')]
        with self.server():
            link, _ = self.pair('demo', 'open_url', 'host_browser_open')
            client = HostClient(link.root, link.verify(), 'demo', lambda: ('demo', 1), {'browser.open': opened})
            self.addCleanup(client.close)
            ticket = client.negotiate('a', 'b', browser='visible')
            ticket.update(tools=['open_url'], dispatch='auto')
            question = 'Open ' + url + ' and tell me whether it opened.'
            self.assertEqual(client.ask(ticket, question, lambda e: e['tool'] == 'host_browser_open'), 'completed')
            self.assertEqual([t['name'] for t in self.fake.requests[0]['body']['tools']], ['host_browser_open'])
            self.assertEqual(observed, [url])
            self.assertFalse(self.sent)

    def test_auto_ready_mcp_method_is_bounded_by_request_and_opt_in(self):
        server = self.hub.servers['windows'] = FakeServer('windows')
        server.output = '1920x1080'
        with self.server() as client:
            _, auth = self.pair('demo', 'mcp_displays', 'mcp_read', 'mcp_click')
            self.assertEqual(self.caps(auth)['dispatch']['auto_tools'], [])
            self.route['routing'] = dict(enabled=True, mcp=True)
            missing = dict(self.body(auth), tools=['mcp_click'], dispatch='auto')
            self.assertEqual(client.post(md.TURNS, headers=auth, json=missing).status_code, 403)
            for enabled in (False, True):
                self.route['routing'] = dict(enabled=True, mcp=enabled)
                body = dict(self.body(auth, '查看我的显示器分辨率'), dispatch='auto', tools=['mcp_displays'])
                self.fake.responses = [call('op', {}, 'mcp_displays'), answer('done')]
                prompts = []
                events = self.send(auth, body, lambda row, url: prompts.append(row['tool']) or dict(approved=True))
                self.assertEqual(prompts, ['mcp_displays'] if enabled else [], events)
                self.assertEqual(server.calls, [('DisplayInventory', {})] if enabled else [])
                request = json.loads(self.select.call_args.args[0].content)
                self.assertEqual(set(request['format']['properties']['tools']['items']['enum']),
                                 {'mcp_displays', 'answer', 'unsure'})
                self.assertEqual(set(json.loads(request['messages'][-1]['content'])['extensions']), {'mcp_displays'})

    def test_cloud_route_persists_without_replacing_local_fallback(self):
        public = self.cfg.public()
        public['coordination']['mode'] = 'cloud'
        self.cfg.save(public)
        saved = Configuration(self.path.parent)
        self.assertEqual(saved.runtime('agent')['provider'], 'dashscope')
        self.assertEqual(saved.runtime('agent')['mode'], 'cloud')
        self.assertEqual(saved.runtime('agent')['model'], 'qwen4-35b-a3b')
        public = saved.public()
        public['coordination']['offline'] = True
        saved.save(public)
        self.assertEqual(saved.runtime('agent')['provider'], 'ollama')
        self.assertTrue(saved.runtime('agent')['offline'])

    def test_request_tool_during_turn(self):
        self.chat_setup()
        with self.server():
            _,auth=self.pair('castorice-md')
            _,other=self.pair('another-client')
            for permission in ['deny','once','always','granted']:
                self.fake.requests.clear()
                self.fake.responses=[call('op',{'name':'Demo'},'search_apps'),answer('done')]
                body=dict(self.body(auth,'能找找 Demo 吗'),tools=[],proposals=True,request_access=True,
                          inline_review=True,review_surface='chat',owner_window=311)
                seen=[]
                self.release_card.clear()
                self.ready_card.clear()
                with self.client.stream('POST',md.TURNS,headers=auth,json=body) as response:
                    response.raise_for_status()
                    events=[]
                    for e in stream(response):
                        events.append(e)
                        if e.get('review_surface')!='chat':
                            continue
                        self.assertTrue(self.ready_card.wait(4))
                        self.ready_card.clear()
                        seen.append(e['review_kind'])
                        if e['review_kind']=='app_permission':
                            self.assertEqual(self.slot.tool_grant,'search_apps')
                            self.choice=(permission,None)
                        else:
                            self.choice=('once',None)
                        rect=dict(x=1,y=1,width=400,height=400)
                        url=hp.ROOT+'/turns/'+body['request_id']+'/reviews/'+e['review_ref']+'/layout'
                        frame=dict(seq=1,step_id=e['step_id'],visible=True,slot=rect,viewport=rect)
                        self.client.post(url,headers=auth,json=frame).raise_for_status()
                        self.release_card.set()
                        self.assertTrue(self.slot.stop.wait(3))
                        self.release_card.clear()
                self.assertEqual(seen,([] if permission=='granted' else ['app_permission'])+
                                 ([] if permission=='deny' else ['search_apps']),str(events)[:950])
                self.assertEqual('search_apps' in self.caps(auth)['tools'],permission in ('always','granted'))
                self.assertNotIn('search_apps',self.caps(other)['tools'])
                self.dialog.assert_not_called()

    def test_cloud_bili_opt_in_and_auto_launch(self):
        self.route = dict(mode='cloud', provider='dashscope', model='qwen4-35b-a3b',
                          api_key='offline-test-key',base_url='https://dashscope.aliyuncs.com/compatible-mode/v1')
        choices=Mock(return_value=('deny',None))
        self.enable_popup(choices)
        with self.server():
            _,auth=self.pair('castorice-md')
            self.assertEqual(self.caps(auth)['dispatch']['bili_proposal'],1)
            events=self.popup_turn(auth,proposals=True,bili_proposal=True)
            self.assertEqual([e['status'] for e in events if e['type']=='step.end'],['declined'],events)
            self.assertFalse(self.sent)
            self.assertFalse(self.fake.requests)
            self.fake.responses=[call('offer',{},'request_bilibili'),answer('等待确认')]
            body=dict(self.auto_request(auth,'帮我播放B站原神官方芙宁娜角色演示视频'),proposals=True,bili_proposal=True)
            with self.client.stream('POST',md.TURNS,headers=auth,json=body) as response:
                response.raise_for_status()
                events=list(stream(response))
            self.assertTrue(any(e['type']=='step.end' and e['status']=='completed' and e['step_id']=='offer' for e in events),events)
            self.assertIn('request_bilibili',str(self.fake.requests[0]['body'].get('tools')))

    def test_media_tools_are_negotiated_per_turn(self):
        self.route = dict(mode='cloud', provider='dashscope', model='qwen4-35b-a3b',
                          api_key='offline-test-key', base_url='https://dashscope.aliyuncs.com/compatible-mode/v1')
        with self.server():
            _, auth = self.pair('castorice-md')
            offered = self.caps(auth)['dispatch']['media_tools']
            self.assertEqual(set(offered), {'request_bili_live', 'request_radio'})
            for bad in [dict(media_tools=['launch_app']), dict(media_tools=['request_radio'] * 2),
                        dict(media_tools=offered, tools=[]), dict(media_tools=offered, proposals=False),
                        dict(media_tools=offered, dispatch='explicit')]:
                body = dict(self.auto_request(auth, '播放直播'), proposals=True)
                body.update(bad)
                self.assertEqual(self.client.post(md.TURNS, headers=auth, json=body).status_code, 422)
            self.assertFalse(self.fake.requests)
            for question, name, args in [('打开原神直播', 'request_bili_live', {}),
                                         ('播放暖声故事电台', 'request_radio', {'title':'暖声故事'})]:
                self.fake.requests.clear()
                self.fake.responses = [call('offer', args, name), answer('等待确认')]
                body = dict(self.auto_request(auth, question), proposals=True, media_tools=[name])
                with self.client.stream('POST', md.TURNS, headers=auth, json=body) as response:
                    response.raise_for_status()
                    events = list(stream(response))
                tools = str(self.fake.requests[0]['body'].get('tools'))
                self.assertIn(name, tools)
                self.assertNotIn(next(t for t in offered if t != name), tools)
                ends = [e for e in events if e['type']=='step.end' and e['step_id']=='offer']
                self.assertEqual([e['status'] for e in ends], ['completed'])
                self.assertEqual(ends[0]['output'], args)
                self.assertFalse(self.sent)
            self.fake.requests.clear()
            self.fake.responses = [answer('ok')]
            self.send(auth, dict(self.auto_request(auth,'你好'), proposals=True), lambda *_:self.fail('unexpected'))
            for name in offered:
                self.assertNotIn(name, str(self.fake.requests[0]['body'].get('tools')))

    def test_paired_proposals(self):
        self.route = dict(mode='cloud', provider='dashscope', model='qwen4-35b-a3b', api_key='offline-test-key',
                          base_url='https://dashscope.aliyuncs.com/compatible-mode/v1')
        with self.server():
            _,auth=self.pair('castorice-md')
            for question,name,args in [
                ('来点周兴哲的挚友','request_song',dict(title='挚友',artist='周兴哲')),
                ('我想重温胡歌那部繁花','request_screening',dict(title='繁花',actor='胡歌',kind='drama')),
                ('出门带伞吗','request_weather',dict(city='')),
                ('放一下繁花','ask_media_kind',dict(title='繁花',options=['drama','song']))]:
                self.fake.requests.clear()
                self.fake.responses=[call('offer',args,name),answer('等待确认')]
                body=dict(self.body(auth,question),tools=[],proposals=True)
                with self.client.stream('POST',md.TURNS,headers=auth,json=body) as response:
                    response.raise_for_status()
                    events=list(stream(response))
                self.assertNotIn('approval.required',[e['type'] for e in events])
                self.assertIn(name,str(self.fake.requests[0]['body'].get('tools')))
                ends=[e for e in events if e['type']=='step.end' and e['step_id']=='offer']
                self.assertEqual(len(ends),1,str(events)[:800])
                self.assertEqual(ends[0]['status'],'completed',ends)
                for field,value in args.items():
                    self.assertEqual(ends[0]['output'][field],value)
                self.assertFalse(self.sent)
            self.fake.requests.clear()
            self.fake.responses=[answer('hello')]
            self.send(auth,dict(self.body(auth,'hello'),tools=[]),lambda *_:self.fail('unexpected'))
            self.assertNotIn('request_song',str(self.fake.requests[0]['body'].get('tools')))

    def test_two_inline_decisions_same_step(self):
        self.route=dict(mode='cloud', provider='dashscope',model='qwen4-35b-a3b',api_key='offline-test-key',
                        base_url='https://dashscope.aliyuncs.com/compatible-mode/v1')
        server=self.hub.servers['windows']=FakeServer('windows')
        server.output='DISPLAY_PRIVATE_FIXTURE'
        self.chat_setup()
        with self.server():
            _,auth=self.pair('demo','mcp_displays','search_apps')
            self.fake.responses=[call('op',{},'mcp_displays'),answer('done')]
            body=dict(self.body(auth,'查询显示器'),tools=['mcp_displays'],inline_review=True,review_surface='chat',owner_window=311)
            seen=[]
            with self.client.stream('POST',md.TURNS,headers=auth,json=body) as response:
                response.raise_for_status()
                for e in stream(response):
                    self.assertNotEqual(e['type'],'approval.required')
                    if e.get('review_surface')!='chat':
                        continue
                    self.assertTrue(self.ready_card.wait(3))
                    self.ready_card.clear()
                    seen.append(e['review_kind'])
                    self.assertNotIn(server.output,str(e))
                    self.choice=('once' if len(seen)==1 else 'deny',None)
                    rect=dict(x=1,y=1,width=400,height=350)
                    url=hp.ROOT+'/turns/'+body['request_id']+'/reviews/'+e['review_ref']+'/layout'
                    self.client.post(url,headers=auth,json=dict(seq=1,step_id=e['step_id'],visible=True,slot=rect,viewport=rect)).raise_for_status()
                    self.release_card.set()
                    self.assertTrue(self.slot.stop.wait(3))
                    self.release_card.clear()
            self.assertEqual(seen,['mcp_displays','cloud_export'])
            self.assertNotIn(server.output,str(self.fake.requests))
            self.dialog.assert_not_called()

    def test_cloud_action_and_result_are_separate_decisions(self):
        self.route = dict(mode='cloud', provider='dashscope', model='qwen4-35b-a3b', api_key='offline-test-key',
                          base_url='https://dashscope.aliyuncs.com/compatible-mode/v1')
        server = self.hub.servers['windows'] = FakeServer('windows')
        server.output = 'DISPLAY_PRIVATE_FIXTURE'
        with self.server():
            _, auth = self.pair('demo', 'mcp_displays', 'search_apps')
            self.assertEqual(self.caps(auth)['execution']['local_results'], 'preview_each')
            self.assertEqual(self.caps(auth)['compat_tools'], [])
            for action, export in ((False, False), (True, False), (True, True)):
                self.fake.responses = [call('op', {}, 'mcp_displays'), answer('done')]
                self.fake.requests.clear()
                server.calls.clear()
                reviews = []
                def approve(row, url):
                    reviews.append(row['tool'])
                    if row['tool'] == 'cloud_export':
                        self.assertIn(server.output, row['summary'])
                        return dict(approved=export)
                    return dict(approved=action)
                body = dict(self.body(auth, '查询显示器'), tools=['mcp_displays'])
                events = self.send(auth, body, approve)
                self.assertEqual(reviews, ['mcp_displays'] + (['cloud_export'] if action else []), events)
                self.assertEqual(len(server.calls), int(action))
                self.assertEqual(server.output in str(self.fake.requests), export)

    def test_reference_client_no_host_does_not_widen_scope(self):
        with self.server():
            link, _ = self.pair('demo', 'search_apps')
            client = HostClient(link.root, link.verify(), 'demo', lambda: ('demo', '1'), {})
            self.addCleanup(client.close)
            with self.assertRaises(ValueError):
                client.plan('a', 'b', ['open_url'])
            ticket = client.plan('a', 'b', [])
            self.fake.responses = [answer('hello')]
            self.assertEqual(client.ask(ticket, 'hi', lambda _: False), 'completed')
            self.assertFalse(self.fake.requests[0]['body'].get('tools'))
