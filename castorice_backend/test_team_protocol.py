"""Team discovery, asset isolation and observation without replaying model actions."""
import asyncio
import base64
import io
import json
import sys
import threading
import unittest
import zipfile
from contextlib import aclosing
from pathlib import Path
from unittest.mock import patch

import isolated_data  # noqa: F401
import test_host_pairing as hp
import test_md_bridge as md
from agent import events as ev
from agent.engine import Turn
from agent.team import ACTORS
from agent.team_feed import Timeline
from agent.team_profiles import MANIFEST, Profiles, sha
from test_agent_engine import answer
from test_coordination import QUESTION, PLAN
from test_host_protocol import stream

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
try:
    from host_client import HostClient
finally:
    sys.path.pop(0)

GIF = base64.b64decode('R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==')
TEAM = '/api/settings/team'


def pack(bad=False):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        for key in ACTORS:
            z.writestr('team/' + key + '.gif', GIF)
        z.writestr(MANIFEST, json.dumps(dict(version=1, avatars={k:sha(GIF) for k in ACTORS})))
        if bad:
            z.writestr('../outside', 'no')
    return buf.getvalue()


def start(key='a', name='Robin', index=1, **extra):
    return ev.StepStart(step_id=key, tool='subtask', label='queued',
                        input=dict(agent=name, task='review', index=index, **extra))


def end(key='a', status='completed'):
    return ev.StepEnd(step_id=key, status=status, summary='summary', output='result')


def payload(item):
    return json.loads(item.split('data: ',1)[1])


class FeedTests(unittest.IsolatedAsyncioTestCase):
    async def test_attempts_dependencies_and_resume(self):
        feed = Timeline('one', 'message')
        feed.observe(start())
        cursor = feed.cursor()
        feed.observe(ev.ApprovalRequired(approval_id='sensitive-id', step_id='a', tool='web_search',
                                         arguments_summary='do not forward'))
        feed.observe(end(status='failed'))
        feed.observe(start('b', name='Hyacine', attempt=2))
        feed.observe(end('b'))
        feed.observe(start('c', name='Denia·Dark', index=2, after=[1]))
        feed.observe(ev.StepStart(step_id='skip', tool='dependency', label='omit', input=dict(index=3, after=[2])))
        feed.observe(end('skip','cancelled'))
        feed.finish()
        seen = [payload(item) async for item in feed.events(cursor, lambda: None)]
        self.assertEqual(seen[0]['node']['status'], 'waiting_approval')
        self.assertNotIn('sensitive-id', str(seen))
        self.assertNotIn('do not forward', str(seen))
        self.assertEqual(seen[-1]['type'], 'team.end')
        _, b, c, skip = feed.snapshot()['nodes']
        self.assertEqual(b['retry_of'], 'a')
        self.assertEqual(c['depends_on'], ['b'])
        self.assertEqual(c['agent_id'], 'denia-dark')
        self.assertEqual(c['status'], 'cancelled')
        self.assertEqual(skip['status'], 'skipped')

    async def test_slow_observer_resync_and_cancellation(self):
        feed = Timeline('one','message')
        old = feed.cursor()
        feed.observe(start())
        for i in range(150):
            feed.observe(ev.StepProgress(step_id='a',detail=str(i)))
        async with aclosing(feed.events(old,lambda:None)) as observer:
            update = payload(await anext(observer))
            self.assertEqual(update['type'],'team.snapshot')
            self.assertEqual(update['nodes'][0]['detail'],'149')
        self.assertEqual(feed.status,'running')
        feed.observe(end())
        feed.finish('completed')
        self.assertEqual([payload(i)['type'] async for i in feed.events('other.1',lambda:None)],['team.snapshot'])


class TeamHTTP(unittest.TestCase):
    server = md.MDTests.server
    discover = hp.PairingTests.discover
    start = hp.PairingTests.start
    pair = hp.PairingTests.pair
    body = hp.PairingTests.body
    review = hp.PairingTests.review
    revoke = hp.PairingTests.revoke
    configure = md.MDTests.configure

    def setUp(self):
        hp.PairingTests.setUp(self)
        self.store = Profiles(self.path.parent)
        self.enterContext(patch.object(md, 'agent_router', self.router(md.agent_router)))
        self.enterContext(patch.object(Profiles, 'default', return_value=self.store))

    def router(self, factory):
        return lambda *a, **kw: factory(*a, **kw, team_data=self.path.parent)

    def settings(self):
        return self.client.get(TEAM,headers=self.ui).raise_for_status().json()

    def test_gif_pack_cache_aliases_old_keys_and_rollback(self):
        with self.server() as c:
            link,auth = self.pair('team-reader')
            ref = HostClient(link.root, link.verify(), 'team-reader', lambda:('a',1), {})
            self.addCleanup(ref.close)
            self.configure().raise_for_status()
            self.assertEqual(c.get(hp.ROOT+'/team').status_code,401)
            self.assertEqual(c.get(TEAM, headers=auth).status_code,403)
            empty = ref.team()
            self.assertEqual(len(empty['cards']),7)
            self.assertTrue(all(not t['avatar'] for t in empty['cards']))
            self.assertIsNone(ref.team(empty['revision']))
            url = TEAM+'/pack?revision='+empty['revision']
            self.assertEqual(c.post(url,headers=self.ui,content=pack(True)).status_code,422)
            self.assertEqual(empty,ref.team())
            installed = c.post(url,headers=self.ui,content=pack()).raise_for_status().json()
            self.assertEqual(c.post(url,headers=self.ui,content=pack()).status_code,409)
            self.assertEqual(c.get('/api/v1/md/team',headers=self.headers).json(),installed)
            card = installed['cards'][0]
            self.assertEqual(ref.avatar(card),GIF)
            path = hp.ROOT+'/'+card['avatar']['path']
            self.assertEqual(c.get(path).status_code,401)
            response = c.get(path, headers=auth)
            self.assertEqual(c.get(path,headers={**auth,'If-None-Match':response.headers['etag']}).status_code,304)
            self.assertEqual(c.get(path.replace(sha(GIF),'x'),headers=auth).status_code,404)
            self.assertEqual(c.get('/api/v1/agent/'+card['avatar']['path'],headers=auth).status_code,403)
            revision = installed['revision']
            self.assertEqual(c.post(TEAM+'/avatars/robin?revision='+revision,headers=self.ui,content=b'not a GIF').status_code,422)
            self.assertEqual(c.put(TEAM,headers=self.ui,json=dict(revision=revision,names={'robin':'Denia'})).status_code,422)
            saved = c.put(TEAM,headers=self.ui,json=dict(revision=revision,names={'robin':'小鸟'})).raise_for_status().json()
            self.assertEqual(saved,Profiles(self.path.parent).catalog())
            self.assertEqual(next(x for x in ref.team()['cards'] if x['id']=='robin')['display_name'],'小鸟')
            self.assertFalse(self.fake.requests)
            self.revoke(link).raise_for_status()
            self.assertEqual(c.get(path,headers=auth).status_code,401)

    def test_real_coordination_history_and_cross_application_isolation(self):
        self.fake.responses = [answer(v) for v in (PLAN, 'a', 'b', 'c', 'final')]
        with self.server() as c:
            link,auth = self.pair('demo')
            _,other = self.pair('other')
            ref = HostClient(link.root,link.verify(),'demo',lambda:('tab',1),{})
            self.addCleanup(ref.close)
            self.assertEqual(c.get(md.CAPS,headers=auth).json()['team_protocol']['version'],1)
            body=self.body(auth,QUESTION)
            c.post(md.TURNS,json=body,headers=auth).raise_for_status()
            key=body['request_id']
            info=ref.team_snapshot(key)
            self.assertEqual(info['status'],'completed')
            self.assertEqual(len(info['nodes']),3)
            self.assertEqual(set(info['nodes'][2]['depends_on']),{n['id'] for n in info['nodes'][:2]})
            self.assertEqual(info['nodes'][2]['output'],'c')
            self.assertEqual(len({n['agent_id'] for n in info['nodes']}),3)
            restored,=list(ref.watch_team(key,info['cursor']))
            self.assertEqual(restored['nodes'],info['nodes'])
            for suffix in ('/team','/team/events'):
                self.assertEqual(c.get(md.TURNS+'/'+key+suffix,headers=other).status_code,404)
            self.assertEqual(len(self.fake.requests),5)

    def test_observer_detach_and_resume_during_active_turn(self):
        gate=threading.Event()
        async def events(turn):
            yield ev.MessageStart(message_id=turn.message_id)
            yield start()
            await asyncio.to_thread(gate.wait,6)
            yield ev.StepProgress(step_id='a', detail='checking')
            yield end()
            yield ev.MessageEnd(message_id=turn.message_id,status='completed')
        with self.server() as c, patch.object(Turn,'events',events):
            _,auth = self.pair('demo')
            body = self.body(auth)
            watch = md.TURNS+'/'+body['request_id']+'/team/events'
            with c.stream('POST',md.TURNS,json=body,headers=auth) as response:
                owner=stream(response)
                next(e for e in owner if e['type']=='step.start')
                with c.stream('GET',watch,headers=auth) as first:
                    snapshot=next(stream(first))
                    self.assertEqual(snapshot['nodes'][0]['status'],'queued')
                with c.stream('GET',watch,headers={**auth,'Last-Event-ID':snapshot['cursor']}) as second:
                    gate.set()
                    updates=list(stream(second))
                self.assertEqual([e['type'] for e in updates],['team.task','team.task','team.end'])
                self.assertEqual(updates[0]['node']['detail'],'checking')
                self.assertEqual(list(owner)[-1]['status'],'completed')
