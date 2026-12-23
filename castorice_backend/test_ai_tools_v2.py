"""Dynamic tool metadata must never grant permission or cross a pairing."""
import hashlib
import json
import uuid
import unittest

import test_host_pairing as hp
import test_md_bridge as md
from test_agent_engine import call, answer
from test_host_protocol import stream


class DynamicCatalogTests(unittest.TestCase):
    server = md.MDTests.server
    discover = hp.PairingTests.discover
    start = hp.PairingTests.start
    review = hp.PairingTests.review
    pair = hp.PairingTests.pair
    body = hp.PairingTests.body

    def setUp(self):
        hp.PairingTests.setUp(self)

    def test_paired_delta_and_execution(self):
        with self.server() as c:
            grants = ('host_app_actions_list', 'host_app_actions_invoke')
            _, a = self.pair('castorice-md', *grants)
            _, b = self.pair('other-client', *grants)
            _, denied = self.pair('no-grant')
            raw = json.dumps(dict(name='ext_demo', description='Test lookup',
                                  parameters=dict(type='object', properties={}, additionalProperties=False)))
            key = hashlib.sha256(raw.encode()).hexdigest()
            instance = uuid.uuid4().hex

            def offer(auth, client, entries, space='docs', ops=None):
                req = self.body(auth, '工具箱自检')
                req.update(space_id=space, dispatch='explicit')
                body = {k: req[k] for k in ('request_id', 'route_id', 'session_id', 'space_id')}
                body.update(versions=[1], client_id=client, instance_id=instance, revision=0, scope_id='demo',
                            capabilities=ops or ['app.actions.list', 'app.actions.invoke'],
                            ai_tools=dict(version=2, refs=[key], entries=entries))
                return req, c.post(hp.ROOT + '/negotiate', headers=auth, json=body)

            self.assertEqual(c.get(md.CAPS, headers=a).json()['host_protocol']['ai_tools'], 2)
            self.assertEqual(offer(denied, 'no-grant', {key: raw})[1].status_code, 403)
            self.assertEqual(offer(a, 'castorice-md', {key: raw + 'x'})[1].status_code, 422)
            self.assertEqual(offer(a, 'castorice-md', {key: raw}, ops=['app.settings.set'])[1].status_code, 422)
            offer(a, 'castorice-md', {key: raw})[1].raise_for_status()
            self.assertEqual(offer(b, 'other-client', {})[1].status_code, 409)
            self.assertEqual(offer(a, 'castorice-md', {}, 'other')[1].status_code, 409)
            req, result = offer(a, 'castorice-md', {})
            req['host'] = result.raise_for_status().json()['host']
            args = dict(name='ext_demo', arguments={})
            self.fake.responses = [call('demo', args, 'host_app_actions_invoke'), answer('ok')]
            with c.stream('POST', md.TURNS, headers=a, json=req) as response:
                events = stream(response)
                approval = next(e for e in events if e['type'] == 'approval.required')
                path = md.TURNS + '/' + req['request_id']
                c.post(path + '/approvals/' + approval['approval_id'], headers=a,
                       json={'approved': True}).raise_for_status()
                event = next(e for e in events if e['type'] == 'host.call')
                target = path + '/calls/' + event['call_id']
                claim = c.post(target + '/claim', headers=a, json=req['host']).raise_for_status().json()
                self.assertEqual(claim['arguments'], args)
                receipt = {**req['host'], 'permit': claim['permit'], 'status': 'completed',
                           'output': {'text': 'verified'}}
                c.post(target + '/result', headers=a, json=receipt).raise_for_status()
                self.assertEqual(list(events)[-1]['status'], 'completed')
