"""Pairing, reconnect, revocation and isolation over actual loopback HTTP with fake providers."""
import contextlib
import hashlib
import os
import secrets
import sqlite3
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import isolated_data  # noqa: F401
import test_md_bridge as md
from storage import MIGRATIONS
from test_agent_engine import answer
from test_coordination import LOCAL
from test_host_protocol import stream

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
try:
    import host_pairing as pairing
finally:
    sys.path.pop(0)

ROOT = '/api/v1/host'
CLIENTS = '/api/settings/clients'


class PairingTests(unittest.TestCase):
    server = md.MDTests.server
    configure = md.MDTests.configure

    def setUp(self):
        md.MDTests.setUp(self)
        self.route = dict(LOCAL)

    def discover(self):
        return self.client.get(ROOT + '/discovery').raise_for_status().json()

    def start(self, name='test-md', tools=()):
        secret = secrets.token_urlsafe(32)
        hub = self.discover()['hub_id']
        payload = dict(hub_id=hub, client_id=name, tools=list(tools), verifier=hashlib.sha256(secret.encode()).hexdigest())
        info = self.client.post(ROOT + '/pairings/start', json=payload).raise_for_status().json()
        link = pairing.Link(str(self.client.base_url).rstrip('/') + ROOT, hub, name, info['pairing_id'], secret)
        return info, link

    def poll(self, data):
        return self.client.post(ROOT + '/pairings/status', json={k: data[k] for k in ('ticket', 'pairing_id')})

    def review(self, data, tools=(), approve=True):
        return self.client.post(CLIENTS + '/' + data['pairing_id'] + '/review', headers=self.ui,
                                json=dict(code=data['code'], tools=list(tools), approve=approve))

    def pair(self, name, *tools):
        info, link = self.start(name, tools)
        self.review(info, tools).raise_for_status()
        return link, {'Authorization': 'Bearer ' + link.verify()}

    def edit(self, link, revision=1, tools=()):
        return self.client.put(CLIENTS + '/' + link.pairing_id, headers=self.ui,
                               json=dict(revision=revision, tools=list(tools)))

    def revoke(self, link, revision=1):
        return self.client.post(CLIENTS + '/' + link.pairing_id + '/revoke', headers=self.ui, json=dict(revision=revision))

    def body(self, headers, question='Hello'):
        route = self.client.get(md.CAPS, headers=headers).raise_for_status().json()
        return dict(route_id=route['route_id'], request_id=uuid.uuid4().hex, space_id='docs', session_id='test',
                    messages=[md.user(question)], tools=[])

    def test_no_credentials_or_route_disclosed_and_no_web_pairing(self):
        with self.server() as client:
            info = self.discover()
            self.assertEqual(set(info), {'hub_id', 'protocol', 'pairing_version', 'service'})
            self.assertEqual(client.get(CLIENTS).status_code, 403)
            self.assertEqual(client.get(CLIENTS, headers=self.headers).status_code, 403)
            for headers in (self.headers, self.ui, {'Origin': 'https://example.org'}, {'Sec-Fetch-Site': 'same-origin'}):
                self.assertEqual(client.get(ROOT + '/discovery', headers=headers).status_code, 403)
                self.assertEqual(client.post(ROOT + '/pairings/start', headers=headers, json={}).status_code, 403)
            payload = dict(client_id='test-app', hub_id=info['hub_id'], verifier='a' * 64)
            for extra in [dict(tools=['run_host_code']), dict(tools=['host_browser_click']),
                          dict(tools=['create_chart'] * 2), dict(callback='https://example.org/')]:
                self.assertEqual(client.post(ROOT + '/pairings/start', json={**payload, **extra}).status_code, 422)
            pending, link = self.start(tools=['create_chart'])
            view = client.get(CLIENTS, headers=self.ui).raise_for_status()
            self.assertEqual(view.json()['pending'][0]['code'], pending['code'])
            self.assertNotIn(pending['ticket'], view.text)
            self.assertNotIn(link.secret, view.text)
            self.assertNotIn('verifier', view.text)
            self.assertEqual(self.poll(pending).json()['status'], 'pending')
            self.assertEqual(self.poll(pending).status_code, 429)
            self.assertEqual(self.poll(dict(pending, ticket='x' * 43)).status_code, 410)
            wrong = '000000' if pending['code'] != '000000' else '000001'
            self.assertEqual(self.review(dict(pending, code=wrong)).status_code, 409)
            self.assertEqual(self.review(pending, ['host_browser_open']).status_code, 403)
            self.review(pending, approve=False).raise_for_status()
            self.assertEqual(self.poll(pending).json()['status'], 'denied')
            self.assertEqual(self.review(pending).status_code, 409)
            with self.assertRaises(PermissionError):
                link.verify()

    def test_pending_expiration_and_pending_capacity(self):
        with self.server(), patch('agent.pairing.TTL', -1):
            data, _ = self.start()
            self.assertEqual(self.poll(data).status_code, 410)
            self.assertEqual(self.review(data).status_code, 409)
        with self.server() as client, patch('agent.pairing.LIMIT', 1):
            self.start()
            self.assertEqual(client.post(ROOT + '/pairings/start', json=dict(
                hub_id=self.discover()['hub_id'], client_id='another', verifier='1' * 64)).status_code, 429)

    def test_migration_from_v5_and_persistence_across_server_restart(self):
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            for migration in MIGRATIONS[:5]:
                db.executescript(migration)
            db.execute('PRAGMA user_version=5')
            db.execute('UPDATE md_link SET revision=7, verifier=?, generation=?',
                       (hashlib.sha256(self.token.encode()).hexdigest(), uuid.uuid4().hex))
            db.commit()
        with self.server() as c:
            self.assertEqual(c.get(md.CAPS, headers=self.headers).status_code, 200)
            info, link = self.start(tools=['create_chart', 'host_browser_open'])
            self.review(info, ['create_chart']).raise_for_status()
            self.assertEqual(self.poll(info).json()['status'], 'approved')
            bearer = link.verify()
            self.assertNotIn(link.secret, str([dict(row) for row in self.log.database.query('SELECT * FROM host_links')]))
        with self.server() as c:
            self.assertEqual(self.discover()['hub_id'], link.hub_id)
            renewed = pairing.Link(str(c.base_url).rstrip('/') + ROOT, link.hub_id, link.client_id, link.pairing_id, link.secret)
            self.assertEqual(renewed.verify(), bearer)
            data = c.get(md.CAPS, headers={'Authorization': 'Bearer ' + bearer}).raise_for_status().json()
            self.assertEqual(data['tools'], ['create_chart'])
            self.assertFalse(data['host_protocol']['operations']['browser.open']['granted'])
            self.assertEqual(c.get(md.CAPS, headers=self.headers).status_code, 200)
            self.assertEqual(self.poll(info).status_code, 410)

    def test_permissions_history_and_negotiation_are_scoped(self):
        with self.server() as c:
            self.configure().raise_for_status()
            a, ha = self.pair('first', 'host_browser_open')
            b, hb = self.pair('second', 'create_chart')
            x, y = self.body(ha), self.body(hb)
            self.assertNotEqual(x['route_id'], y['route_id'])
            offer = {k: x[k] for k in ('request_id', 'route_id', 'session_id', 'space_id')}
            offer.update(versions=[1], client_id='second', instance_id=uuid.uuid4().hex,
                         scope_id='tab', revision=1, browser='visible', capabilities=['browser.open'])
            self.assertEqual(c.post(ROOT + '/negotiate', headers=ha, json=offer).status_code, 403)
            offer['client_id'] = 'first'
            binding = c.post(ROOT + '/negotiate', headers=ha, json=offer).raise_for_status().json()['host']
            self.assertEqual(c.post(md.TURNS, headers=hb, json=dict(y, host=binding)).status_code, 409)
            self.assertEqual(c.post(md.TURNS, headers=ha, json=dict(x, tools=['create_chart'])).status_code, 403)
            self.fake.responses = [answer('one'), answer('two')]
            c.post(md.TURNS, headers=ha, json=x).raise_for_status()
            path = md.TURNS + '/' + x['request_id']
            self.assertEqual(c.get(path, headers=hb).status_code, 404)
            self.assertEqual(c.get(path, headers=self.headers).status_code, 404)
            self.assertEqual(c.post(path + '/cancel', headers=hb).status_code, 404)
            self.assertEqual(c.get(path, headers=ha).status_code, 200)
            self.edit(a, tools=['create_chart']).raise_for_status()
            self.assertEqual(self.revoke(a).status_code, 409)
            self.assertEqual(c.post(md.TURNS, headers=ha, json=dict(x, request_id=uuid.uuid4().hex)).status_code, 409)
            self.revoke(a, revision=2).raise_for_status()
            self.assertEqual(c.get(md.CAPS, headers=ha).status_code, 401)
            self.assertEqual(c.get(md.CAPS, headers=self.headers).status_code, 200)
            c.post(ROOT + '/turns', headers=hb, json=y).raise_for_status()
            self.assertEqual(c.get(md.CAPS, headers=hb).json()['tools'], ['create_chart'])
            self.assertEqual(self.revoke(b).status_code, 200)

    def test_product_access_is_independent_local_and_opt_in(self):
        from agent.host_tools import APP_OPS, AppChange, AppText, grant, reason
        from pydantic import ValidationError
        for name in APP_OPS:
            self.assertEqual(reason(name, LOCAL), '')
            for route in (dict(LOCAL, mode='hybrid'), dict(LOCAL, mode='cloud'),
                          dict(LOCAL, hybrid={'inference':'local'}), dict(LOCAL, offline=True)):
                self.assertTrue(reason(name,route))
        for v in (True, '80', float('inf'), float('nan')):
            with self.assertRaises(ValidationError):
                AppChange.model_validate({'key':'cards','value':v})
        with self.assertRaises(ValidationError):
            AppText(text='   ')
        with self.server() as c:
            self.configure('host_app_settings_set').raise_for_status()
            _, auth=self.pair('castorice-md')
            rows=c.get(CLIENTS+'/catalog',headers=self.ui).raise_for_status().json()['tools']
            self.assertEqual({t['name'] for t in rows if t['name'].startswith('host_app_')},
                             {grant(k) for k in APP_OPS})
            for headers, status in ((auth,200),(self.headers,403)):
                req = self.body(headers)
                caps=c.get(ROOT+'/capabilities',headers=headers).raise_for_status().json()
                self.assertFalse(any(caps['host_protocol']['operations'][k]['granted'] for k in APP_OPS))
                offer={k:req[k] for k in ('request_id','route_id','session_id','space_id')}
                offer.update(versions=[1], client_id='castorice-md',instance_id=uuid.uuid4().hex,
                             scope_id='scene',revision=1,capabilities=list(APP_OPS))
                response=c.post(ROOT+'/negotiate',headers=headers,json=offer)
                self.assertEqual(response.status_code,status)
                if status==200:
                    self.assertFalse(response.json()['accepted'])
                    self.assertIsNone(response.json()['host'])
                    self.assertEqual(set(response.json()['rejected'].values()),{'not_granted'})

    def test_md_no_write_receipt_never_announces_success(self):
        with self.server() as c:
            _, auth=self.pair('castorice-md','host_app_settings_set','create_chart')
            req=self.body(auth,'把卡片透明度调到 80%')
            req['tools']=['create_chart']
            offer={k:req[k] for k in ('request_id','route_id','session_id','space_id')}
            offer.update(versions=[1],client_id='castorice-md',instance_id=uuid.uuid4().hex,
                         scope_id='scene',revision=1,capabilities=['app.settings.set'])
            req['host']=c.post(ROOT+'/negotiate',headers=auth,json=offer).raise_for_status().json()['host']
            self.fake.responses=[answer('已经完成透明度设置。')]
            with c.stream('POST',md.TURNS,headers=auth,json=req) as resp:
                events=list(stream(resp))
            self.assertNotIn('已经完成透明度设置',str(events))
            self.assertIn('未收到应用的设置更改回执',str(events))
            self.assertFalse(any(e['type']=='host.call' for e in events))
            self.assertEqual([t['name'] for t in self.fake.requests[0]['body']['tools']],['host_app_settings_set'])

    def test_md_setting_once(self):
        from test_agent_engine import call
        with self.server() as c:
            _, auth = self.pair('castorice-md')
            _, other = self.pair('other-app')
            cap = c.get(md.CAPS, headers=auth).json()['host_protocol']
            self.assertEqual(cap['setting_once'], 1)
            self.assertFalse(cap['operations']['app.settings.set']['granted'])
            self.assertEqual(c.get(md.CAPS, headers=other).json()['host_protocol']['setting_once'], 0)
            for outcome in ('allow', 'deny', 'wrong'):
                req = self.body(auth, '帮我把主题背景替换成夏天')
                req['dispatch'] = 'explicit'
                args = {'key': 'lake-season', 'value': 3}
                offer = {k: req[k] for k in ('request_id', 'route_id', 'session_id', 'space_id')}
                offer.update(versions=[1], client_id='castorice-md', instance_id=uuid.uuid4().hex,
                             scope_id='scene', revision=0, browser='none', capabilities=['app.settings.set'],
                             setting_once=args)
                url = ROOT + '/negotiate'
                self.assertEqual(c.post(url, headers=other, json=offer).status_code, 403)
                for extra in (dict(capabilities=['app.actions.invoke']), dict(setting_once={'key': 'cards'}),
                              dict(capabilities=['app.settings.set', 'app.settings.get'])):
                    self.assertEqual(c.post(url, headers=auth, json={**offer, **extra}).status_code, 422)
                req['host'] = c.post(url, headers=auth, json=offer).raise_for_status().json()['host']
                self.fake.responses = [call('summer', args if outcome != 'wrong' else dict(args, value=4),
                                            'host_app_settings_set'), answer('unverified')]
                with c.stream('POST', md.TURNS, headers=auth, json=req) as response:
                    events = stream(response)
                    path = md.TURNS + '/' + req['request_id']
                    approvals, claims = 0, 0
                    for e in events:
                        if e['type'] == 'approval.required':
                            approvals += 1
                            self.assertEqual(e['tool'], 'host_app_settings_set')
                            c.post(path + '/approvals/' + e['approval_id'], headers=auth,
                                   json={'approved': outcome == 'allow'}).raise_for_status()
                        elif e['type'] == 'host.call':
                            claims += 1
                            self.assertEqual((outcome, approvals), ('allow', 1))
                            target = path + '/calls/' + e['call_id']
                            claim = c.post(target + '/claim', headers=auth, json=req['host']).raise_for_status().json()
                            self.assertEqual(claim['arguments'], args)
                            receipt = {**req['host'], 'permit': claim['permit'], 'status': 'completed',
                                       'output': {'text': '已将四季湖景切换为夏季。'}}
                            c.post(target + '/result', headers=auth, json=receipt).raise_for_status()
                    self.assertEqual(approvals, int(outcome != 'wrong'))
                    self.assertEqual(claims, int(outcome == 'allow'))
                self.assertFalse(c.get(md.CAPS, headers=auth).json()['host_protocol']
                                 ['operations']['app.settings.set']['granted'])

    def test_setting_once_reset_scope_and_replay(self):
        from test_agent_engine import call
        with self.server() as c:
            _, auth = self.pair('castorice-md', 'create_chart')
            _, other = self.pair('other-client')
            req = self.body(auth, '恢复默认背景')
            offer = {k: req[k] for k in ('request_id', 'route_id', 'session_id', 'space_id')}
            args = {'key': 'ambient-theme'}
            offer.update(versions=[1], client_id='castorice-md', instance_id=uuid.uuid4().hex,
                         scope_id='scene', revision=0, browser='none', capabilities=['app.settings.reset'],
                         setting_once=args)
            url = ROOT + '/negotiate'
            for extra in (dict(setting_once=dict(args, value=None)), dict(setting_once={'key':'cards'}),
                          dict(browser='visible'), dict(revision=2), dict(capabilities=[]),
                          dict(capabilities=['app.settings.set'], setting_once=dict(args, value=0)),
                          dict(capabilities=['app.settings.set'], setting_once=dict(args, value=True))):
                self.assertEqual(c.post(url, headers=auth, json={**offer, **extra}).status_code, 422)
            req['host'] = c.post(url, headers=auth, json=offer).raise_for_status().json()['host']
            for invalid in (dict(req, dispatch='auto'), dict(req, tools=['create_chart']),
                            {k:v for k,v in req.items() if k!='tools'},
                            dict(req, context=[dict(id='q', title='q', text='q')]),
                            dict(req, messages=[md.user('history'), *req['messages']]),
                            dict(req, session_id='old'), dict(req, space_id='old')):
                self.assertIn(c.post(md.TURNS, headers=auth, json=invalid).status_code, (403,409,422))
            self.assertFalse(self.fake.requests)
            self.fake.responses = [call('reset', args, 'host_app_settings_reset')]
            path = md.TURNS + '/' + req['request_id']
            with c.stream('POST', md.TURNS, headers=auth, json=req) as response:
                events = stream(response)
                review = next(e for e in events if e['type']=='approval.required')
                self.assertFalse(c.post(path+'/steer', headers=auth, json={'text':'extra'}).json()['queued'])
                approve = path+'/approvals/'+review['approval_id']
                self.assertEqual(c.post(approve, headers=auth, json={'approved':True,'scope':'session'}).status_code,400)
                c.post(approve,headers=auth,json={'approved':True}).raise_for_status()
                event = next(e for e in events if e['type']=='host.call')
                target = path+'/calls/'+event['call_id']
                self.assertGreaterEqual(c.post(target+'/claim',headers=other,json=req['host']).status_code,400)
                claim=c.post(target+'/claim',headers=auth,json=req['host']).raise_for_status().json()
                self.assertEqual(claim['arguments'],args)
                self.assertEqual(c.post(target+'/claim',headers=auth,json=req['host']).status_code,409)
                receipt={**req['host'],'permit':claim['permit'],'status':'completed','output':{'text':'reset OK'}}
                c.post(target+'/result',headers=auth,json=receipt).raise_for_status()
                self.assertEqual([e['text'] for e in events if e['type']=='text.delta'],['reset OK'])
            self.assertEqual(c.post(md.TURNS,headers=auth,json=req).status_code,409)
            self.assertFalse(c.get(md.CAPS,headers=auth).json()['host_protocol']['operations']['app.settings.reset']['granted'])
            regular={k:v for k,v in offer.items() if k!='setting_once'}
            regular['request_id']=uuid.uuid4().hex
            self.assertEqual(c.post(url,headers=auth,json=regular).json()['rejected'],{'app.settings.reset':'not_granted'})

    def test_setting_once_requires_local_mode_and_missing_grant(self):
        with self.server() as c:
            self.configure().raise_for_status()
            link, auth=self.pair('castorice-md')
            req=self.body(auth)
            offer={k:req[k] for k in ('request_id','route_id','session_id','space_id')}
            offer.update(versions=[1],client_id='castorice-md',instance_id=uuid.uuid4().hex,
                         scope_id='scene',revision=0,browser='none',capabilities=['app.settings.set'],
                         setting_once={'key':'cards','value':80})
            url=ROOT+'/negotiate'
            self.assertEqual(c.post(url,headers=self.headers,json=offer).status_code,403)
            with patch.dict(self.route,offline=True):
                self.assertEqual(c.get(md.CAPS,headers=auth).json()['host_protocol']['setting_once'],0)
                self.assertEqual(c.post(url,headers=auth,json=offer).status_code,403)
            self.edit(link,tools=['host_app_settings_set']).raise_for_status()
            offer['route_id']=self.body(auth)['route_id']
            self.assertEqual(c.post(url,headers=auth,json=offer).status_code,403)
            del offer['setting_once']
            self.assertEqual(c.post(url,headers=auth,json=offer).json()['accepted'],['app.settings.set'])

    def test_setting_once_expired_call_cannot_be_claimed(self):
        from agent.host_protocol import Channel
        from test_agent_engine import call
        with self.server() as c:
            _, auth = self.pair('castorice-md')
            req = self.body(auth, '把卡片透明度调到 80%')
            args = {'key': 'cards', 'value': 80}
            offer = {k: req[k] for k in ('request_id', 'route_id', 'session_id', 'space_id')}
            offer.update(versions=[1], client_id='castorice-md', instance_id=uuid.uuid4().hex,
                         scope_id='scene', revision=0, browser='none', capabilities=['app.settings.set'],
                         setting_once=args)
            req['host'] = c.post(ROOT + '/negotiate', headers=auth, json=offer).raise_for_status().json()['host']
            self.fake.responses = [call('cards', args, 'host_app_settings_set')]
            path = md.TURNS + '/' + req['request_id']
            with patch('agent.md_bridge.Channel', side_effect=lambda a, c: Channel(a, c, timeout=.5)):
                with c.stream('POST', md.TURNS, headers=auth, json=req) as response:
                    events = stream(response)
                    approval = next(e for e in events if e['type'] == 'approval.required')
                    c.post(path + '/approvals/' + approval['approval_id'], headers=auth,
                           json={'approved': True}).raise_for_status()
                    event = next(e for e in events if e['type'] == 'host.call')
                    remaining = list(events)
                    self.assertTrue(any(e['type'] == 'step.end' and e['status'] == 'failed' for e in remaining))
                    self.assertFalse(any(e['type'] == 'host.call' for e in remaining))
            url = path + '/calls/' + event['call_id'] + '/claim'
            self.assertEqual(c.post(url, headers=auth, json=req['host']).status_code, 409)
            caps = c.get(md.CAPS, headers=auth).json()['host_protocol']
            self.assertFalse(caps['operations']['app.settings.set']['granted'])

    def test_md_summer_setting_requires_live_grant_and_receipt(self):
        from test_agent_engine import call
        with self.server() as c:
            self.configure().raise_for_status()
            _, auth = self.pair('castorice-md', 'host_app_settings_set')
            ops = c.get(md.CAPS, headers=auth).raise_for_status().json()['host_protocol']['operations']
            self.assertEqual({k for k in ops if k.startswith('app.')}, {
                'app.context.get', 'app.help.search', 'app.settings.list', 'app.settings.get',
                'app.settings.set', 'app.settings.reset', 'app.actions.list', 'app.actions.invoke'})
            self.assertTrue(ops['app.settings.set']['granted'])
            self.assertFalse(ops['app.settings.reset']['granted'])
            req = self.body(auth, '帮我把主题背景替换成夏天')
            req['dispatch'] = 'explicit'
            offer = {k: req[k] for k in ('request_id', 'route_id', 'session_id', 'space_id')}
            offer.update(versions=[1], client_id='castorice-md', instance_id=uuid.uuid4().hex,
                         scope_id='scene', revision=0, browser='none', capabilities=['app.settings.set'])
            reply = c.post(ROOT + '/negotiate', headers=auth, json=offer).raise_for_status().json()
            self.assertEqual(reply['accepted'], ['app.settings.set'])
            req['host'] = reply['host']
            args = {'key': 'lake-season', 'value': 3}
            self.fake.responses = [call('summer', args, 'host_app_settings_set'), answer('已切换为夏季')]
            with c.stream('POST', md.TURNS, headers=auth, json=req) as response:
                events = stream(response)
                approval = next(e for e in events if e['type'] == 'approval.required')
                self.assertEqual(approval['tool'], 'host_app_settings_set')
                path = md.TURNS + '/' + req['request_id']
                c.post(path + '/approvals/' + approval['approval_id'], headers=auth,
                       json={'approved': True}).raise_for_status()
                event = next(e for e in events if e['type'] == 'host.call')
                target = path + '/calls/' + event['call_id']
                claim = c.post(target + '/claim', headers=auth, json=req['host']).raise_for_status().json()
                self.assertEqual(claim['arguments'], args)
                receipt = {**req['host'], 'permit': claim['permit'], 'status': 'completed',
                           'output': {'text': '已将四季湖景切换为夏季。'}}
                c.post(target + '/result', headers=auth, json=receipt).raise_for_status()
                rest=list(events)
                self.assertEqual(rest[-1]['status'],'completed')
                self.assertEqual(''.join(e['text'] for e in rest if e['type']=='text.delta'),receipt['output']['text'])
                self.assertEqual(len(self.fake.requests),1)

    def test_product_tool_bound_to_origin(self):
        from test_agent_engine import call
        with self.server() as c:
            self.configure().raise_for_status()
            _, a = self.pair('castorice-md', 'host_app_settings_reset')
            _, b = self.pair('other-app', 'host_app_settings_reset')
            req = self.body(a, '帮我把软件背景换成默认的')
            req['tools'] = []
            offer = {k: req[k] for k in ('request_id', 'route_id', 'session_id', 'space_id')}
            offer.update(versions=[1], client_id='castorice-md', instance_id=uuid.uuid4().hex,
                         scope_id='scene', revision=0, browser='none', capabilities=['app.settings.reset'])
            self.assertEqual(c.post(ROOT + '/negotiate', headers=b, json=offer).status_code, 403)
            reply = c.post(ROOT + '/negotiate', headers=a, json=offer).raise_for_status().json()
            self.assertEqual(reply['accepted'], ['app.settings.reset'])
            req['host'] = reply['host']
            self.fake.responses = [call('reset', {'key':'ambient-theme'}, 'host_app_settings_reset'), answer('Done')]
            with c.stream('POST', md.TURNS, headers=a, json=req) as response:
                events = stream(response)
                approval = next(e for e in events if e['type']=='approval.required')
                path = md.TURNS + '/' + req['request_id']
                c.post(path+'/approvals/'+approval['approval_id'],headers=a,json={'approved':True}).raise_for_status()
                event = next(e for e in events if e['type']=='host.call')
                target = path + '/calls/' + event['call_id']
                self.assertGreaterEqual(c.post(target+'/claim',headers=b,json=req['host']).status_code, 400)
                claim = c.post(target+'/claim',headers=a,json=req['host']).raise_for_status().json()
                self.assertEqual(claim['arguments'], {'key':'ambient-theme'})
                receipt = {**req['host'], 'permit':claim['permit'], 'status':'completed',
                           'output':{'text':'已切回原空间主题'}}
                c.post(target+'/result',headers=a,json=receipt).raise_for_status()
                self.assertEqual(list(events)[-1]['status'],'completed')

    def test_one_revocation_during_host_call_preserves_other_stream(self):
        with self.server() as c:
            self.configure().raise_for_status()
            a, ha = self.pair('reader', 'host_browser_open')
            _, hb = self.pair('writer', 'host_browser_open')
            def request(name, headers):
                body = self.body(headers, 'Open https://example.org/')
                offer = {k: body[k] for k in ('request_id', 'route_id', 'session_id', 'space_id')}
                offer.update(versions=[1], client_id=name, instance_id=uuid.uuid4().hex, scope_id='tab',
                             revision=1, browser='visible', capabilities=['browser.open'])
                body['host'] = c.post(ROOT + '/negotiate', headers=headers, json=offer).raise_for_status().json()['host']
                return body
            x, y = request('reader', ha), request('writer', hb)
            with c.stream('POST', md.TURNS, headers=ha, json=x) as s1, c.stream('POST', md.TURNS, headers=hb, json=y) as s2:
                first, second = stream(s1), stream(s2)
                next(e for e in first if e['type'] == 'approval.required')
                approval = next(e for e in second if e['type'] == 'approval.required')
                self.revoke(a).raise_for_status()
                self.configure(revision=1, enabled=False).raise_for_status()
                self.assertEqual(list(first)[-1]['status'], 'cancelled')
                path = md.TURNS + '/' + y['request_id']
                c.post(path + '/approvals/' + approval['approval_id'], headers=hb, json={'approved': True}).raise_for_status()
                event = next(e for e in second if e['type'] == 'host.call')
                call = path + '/calls/' + event['call_id']
                claim = c.post(call + '/claim', headers=hb, json=y['host']).raise_for_status().json()
                receipt = {**y['host'], 'permit': claim['permit'], 'status': 'completed',
                           'output': {'url': 'https://example.org/', 'visible': True}}
                c.post(call + '/result', headers=hb, json=receipt).raise_for_status()
                self.assertEqual(list(second)[-1]['status'], 'completed')

    def test_ambiguous_hubs_and_delayed_reconnect(self):
        root, dev = pairing.ROOTS
        early = {root: 'a' * 32, dev: 'b' * 32}
        path = self.path.with_suffix('.dpapi')
        with patch.object(pairing, 'discover', return_value=early), patch.object(pairing, 'pair') as begin:
            with self.assertRaises(RuntimeError):
                pairing.connect('test-md', [], path, None)
            begin.assert_not_called()
        link = pairing.Link(root, early[root], 'test-md', '0' * 32, 'test-secret')
        path.touch()
        with patch.object(pairing.Link, 'load', return_value=link), patch.object(pairing.time, 'sleep'), \
             patch.object(pairing, 'discover', side_effect=[{}, {}, early]) as checks, \
             patch.object(pairing.Link, 'verify', return_value='test-bearer') as verify:
            self.assertEqual(pairing.connect('test-md', [], path, None, wait_seconds=20), (root, 'test-bearer'))
            self.assertEqual(checks.call_count, 3)
            self.assertTrue(all(item.args == ((root,),) for item in checks.call_args_list))
            verify.assert_called_once()
            with self.assertRaises(ConnectionError):
                pairing.connect('test-md', [], path, None, roots=(dev,))

    def test_hub_proof_checks_secret_and_hub_identity(self):
        with self.server():
            link, _ = self.pair('proof-test')
            for bad in (pairing.Link(link.root, 'c' * 32, link.client_id, link.pairing_id, link.secret),
                        pairing.Link(link.root, link.hub_id, link.client_id, link.pairing_id, 'z' * 43)):
                with self.assertRaises(PermissionError):
                    bad.verify()

    @unittest.skipUnless(os.name == 'nt', 'Windows credential storage')
    def test_auto_discover_dpapi_remember_and_refuse_other_hub(self):
        with self.server() as c, tempfile.TemporaryDirectory() as folder:
            root = str(c.base_url).rstrip('/') + ROOT
            path = Path(folder) / 'app.dpapi'
            def compare(code, ttl):
                pending, = c.get(CLIENTS, headers=self.ui).json()['pending']
                self.assertEqual(pending['code'], code)
                self.review(pending, ['host_document_selection']).raise_for_status()
            _, token = pairing.connect('demo', ['host_document_selection'], path, compare, [root])
            self.assertNotIn(token.split('.')[-1], path.read_text())
            self.assertEqual(pairing.connect('demo', [], path, None, [root]), (root, token))
            link = pairing.Link.load(path)
            with patch.object(pairing, 'discover', return_value={root: 'b' * 32}):
                with self.assertRaises(ConnectionError):
                    pairing.connect('demo', [], path, None, [root])
            self.revoke(link).raise_for_status()
            with self.assertRaises(PermissionError):
                pairing.connect('demo', [], path, None, [root])
            self.assertFalse(c.get(CLIENTS, headers=self.ui).json()['pending'])
