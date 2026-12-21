"""Shared process and setup requests, using isolated state and an injectable monotonic clock."""
import unittest
import uuid
from unittest.mock import patch

from fastapi import HTTPException

import isolated_data  # noqa: F401
import test_host_pairing as hp
import test_md_bridge as md
from agent.service import Service, Acquire, Handle, TTL, GRACE

BASE = hp.ROOT + '/service'


class Lifetimes(unittest.TestCase):
    def test_automatic_exit_requires_managed_quiet_session(self):
        now = 0
        service = Service(lambda: now)
        now = GRACE + 1
        self.assertFalse(service.drain(idle=True))
        self.assertFalse(service.drain(update=True))
        service.managed = True
        a = Acquire(instance_id=uuid.uuid4().hex)
        info = service.lease('A', a, 'acquire')
        self.assertEqual(service.lease('A', a, 'acquire'), info)
        self.assertFalse(service.drain(update=True))
        now += TTL + 1
        self.assertFalse(service.drain(idle=True))
        expired = Handle(instance_id=a.instance_id, lease_id=info['lease_id'])
        with self.assertRaises(HTTPException):
            service.lease('A', expired, 'renew')
        now += GRACE
        service.active = 1
        self.assertFalse(service.drain(idle=True))
        service.active = 0
        service.ui_until = now + TTL
        self.assertFalse(service.drain(update=True))
        now += TTL + GRACE
        service.background = lambda: True
        self.assertFalse(service.drain(idle=True))
        service.background = lambda: False
        now += GRACE
        self.assertTrue(service.drain(idle=True))
        with self.assertRaises(HTTPException):
            service.lease('B', a, 'acquire')


class ServiceHTTP(unittest.TestCase):
    server = md.MDTests.server
    configure = md.MDTests.configure
    discover = hp.PairingTests.discover
    start = hp.PairingTests.start
    review = hp.PairingTests.review
    pair = hp.PairingTests.pair
    revoke = hp.PairingTests.revoke

    def setUp(self):
        hp.PairingTests.setUp(self)
        self.now = 100
        self.svc = Service(lambda:self.now)
        original = md.agent_router
        self.enterContext(patch.object(md, 'agent_router', lambda *a, **k:original(*a, service=self.svc, **k)))

    def test_scoped_leases_and_revoke(self):
        with self.server() as c:
            self.configure().raise_for_status()
            self.assertEqual(c.get(BASE, headers=self.headers).status_code,403)
            self.assertNotIn('service_protocol', c.get(md.CAPS,headers=self.headers).json())
            link, first = self.pair('first')
            _, second = self.pair('second')
            self.assertEqual(c.get(md.CAPS,headers=first).json()['service_protocol']['version'],1)
            self.assertEqual(c.get(BASE,headers=first).json()['client_id'],'first')
            instance = uuid.uuid4().hex
            def post(action, auth, lease=None):
                body = {'instance_id':instance}
                if lease:
                    body['lease_id']=lease
                return c.post(BASE+'/leases/'+action,json=body,headers=auth)
            a = post('acquire',first).raise_for_status().json()['lease_id']
            b = post('acquire',second).raise_for_status().json()['lease_id']
            self.assertNotEqual(a,b)
            self.assertEqual(post('release',second,a).status_code,409)
            self.assertEqual(self.svc.status()['leases'],2)
            clients = c.get(hp.CLIENTS, headers=self.ui).json()['clients']
            self.assertEqual([c['instances'] for c in clients], [1,1])
            self.assertNotIn('generation', clients[0])
            self.now += 44
            post('renew',second,b).raise_for_status()
            self.revoke(link).raise_for_status()
            self.assertEqual(self.svc.status()['leases'],1)
            self.assertEqual(post('renew',first,a).status_code,401)
            self.now += 45
            post('release',second,b).raise_for_status()
            self.assertFalse(self.svc.status()['in_use'])

    def test_suggestion_cannot_set_keys_or_apply_and_expires(self):
        with self.server() as c:
            link, auth = self.pair('demo')
            old = dict(self.route)
            for bad in ({'api_key':'test'}, {'url':'https://example.org'}, {'provider':'test'}):
                self.assertEqual(c.post(BASE+'/setup',headers=auth,json=dict(mode='local', **bad)).status_code,422)
            def propose():
                data = c.post(BASE+'/setup',headers=auth,json=dict(mode='hybrid',provider='modelbest')).raise_for_status().json()
                self.assertFalse(data['applied'])
                return '/api/settings/setup/' + data['page'].split('/')[-1]
            path = propose()
            self.assertEqual(c.get(path,headers=auth).status_code,403)
            self.assertEqual(c.get(path,headers=self.ui).json()['proposal']['provider'],'modelbest')
            self.now += 181
            self.assertEqual(c.get(path,headers=self.ui).status_code,410)
            path = propose()
            self.revoke(link).raise_for_status()
            self.assertEqual(c.get(path,headers=self.ui).status_code,410)
            self.assertEqual(self.route,old)
            self.assertFalse(self.fake.requests)
