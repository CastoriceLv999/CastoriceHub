"""Real loopback streaming, isolated storage and scripted model responses. No live desktop actions."""
import json
import unittest
import uuid
from unittest.mock import patch

import isolated_data  # noqa: F401
import test_md_bridge as md
from agent.host_protocol import Channel, Offer
from agent.public_web import public_tools
from agent.host_tools import CATALOG, grant, negotiate
from test_agent_engine import answer, call
from test_coordination import LOCAL

ROOT = '/api/v1/host'
URL = 'https://example.org/'


def stream(response):
    for line in response.raise_for_status().iter_lines():
        if line.startswith('data: '):
            yield json.loads(line[6:])


class HostTests(unittest.TestCase):
    server = md.MDTests.server
    configure = md.MDTests.configure
    request = md.MDTests.request

    def setUp(self):
        md.MDTests.setUp(self)
        self.route = dict(LOCAL)
        # The production local registry contains web function tools, not provider-native built-ins.
        self.enterContext(patch.object(md, 'BUILTIN_TOOLS', public_tools()))
        self.c = self.enterContext(self.server())
        self.configure(*(grant(k) for k in CATALOG), 'web_search', 'web_extract').raise_for_status()
        self.body = self.request()
        self.body['messages'][0]['content'] = 'Open ' + URL
        self.path = ROOT + '/turns/' + self.body['request_id']

    def offer(self, *names, **kwargs):
        data = {key: self.body[key] for key in ('request_id', 'route_id', 'space_id', 'session_id')}
        data.update(client_id='castorice-md', instance_id=uuid.uuid4().hex, scope_id='tab1', revision=4,
                    versions=[1], capabilities=names, browser='visible')
        return {**data, **kwargs}

    def post(self, path, data):
        return self.c.post(path, json=data, headers=self.headers)

    def bind(self, *names, **kwargs):
        reply = self.post(ROOT + '/negotiate', self.offer(*names, **kwargs)).raise_for_status().json()
        self.body['host'] = reply['host']
        return reply

    def run_stream(self):
        return self.c.stream('POST', ROOT + '/turns', json=self.body, headers=self.headers)

    def decision(self, event, approve=True):
        url = self.path + '/approvals/' + event['approval_id']
        self.post(url, {'approved': approve}).raise_for_status()

    def next_call(self, events):
        for event in events:
            if event['type'] == 'approval.required':
                self.decision(event)
            if event['type'] == 'host.call':
                self.assertEqual(event['binding'], self.body['host'])
                return self.path + '/calls/' + event['call_id']
        self.fail('no host call received')

    def claim(self, path):
        return self.post(path + '/claim', self.body['host']).raise_for_status().json()

    def receipt(self, claim, output, status='completed'):
        return {**self.body['host'], 'permit': claim['permit'], 'status': status, 'output': output}

    def test_visible_browser_watch_uses_receipts_without_a_model(self):
        self.body['messages'][0]['content'] = '帮我搜索并播放大侦探11季第六案'
        self.body['tools'] = ['web_search']
        self.bind('browser.search', 'browser.open', 'browser.media')
        with self.run_stream() as response:
            events = stream(response)
            path = self.next_call(events)
            claimed = self.claim(path)
            self.assertIn('06案', claimed['arguments']['query'])
            target = 'https://www.mgtv.com/b/123/456.html'
            sources = [{'title':'大侦探 第十一季 第六集', 'url': URL + 'other'},
                       {'title':'大侦探 第十一季 06案（上）', 'url': target}]
            self.post(path + '/result', self.receipt(claimed, {'sources':sources})).raise_for_status()
            path = self.next_call(events)
            claimed = self.claim(path)
            self.assertEqual(claimed['arguments'], {'url':target})
            self.post(path + '/result', self.receipt(claimed, dict(url=target, visible=True))).raise_for_status()
            path = self.next_call(events)
            claimed = self.claim(path)
            self.assertEqual(claimed['arguments'], {'url':target, 'action':'play'})
            receipt = dict(url=target, visible=True, playback='playing', before_ms=500, after_ms=500, fullscreen=False)
            self.assertEqual(self.post(path + '/result', self.receipt(claimed, receipt)).status_code, 422)
            receipt['after_ms'] = 1350
            self.post(path + '/result', self.receipt(claimed, receipt)).raise_for_status()
            self.assertIn('进度已推进', str(list(events)))
        self.assertFalse(self.fake.requests)

    def test_host_does_not_claim_open_means_playback(self):
        self.body['messages'][0]['content'] = '播放 ' + URL
        self.bind('browser.open')
        with self.run_stream() as response:
            events = stream(response)
            path = self.next_call(events)
            claimed = self.claim(path)
            self.post(path + '/result', self.receipt(claimed, dict(url=URL, visible=True))).raise_for_status()
            self.assertIn('未确认播放', str(list(events)))
        self.assertFalse(self.fake.requests)

    def test_host_search_input_and_background_refusal(self):
        self.body['messages'][0]['content'] = '在 ' + URL + ' 搜索科学'
        self.bind('browser.interact')
        with self.run_stream() as response:
            events = stream(response)
            path = self.next_call(events)
            claimed = self.claim(path)
            self.assertEqual(claimed['arguments'], dict(url=URL, action='type', text='科学'))
            self.post(path + '/result', self.receipt(claimed, dict(url=URL, visible=True))).raise_for_status()
            self.assertNotIn('host.call', str(list(events)))
        self.assertFalse(self.fake.requests)
        accepted, rejected = negotiate(Offer.model_validate(self.offer('browser.interact','browser.media', browser='background')),
                                         {grant(k) for k in CATALOG}, self.route)
        self.assertEqual(accepted, [])
        self.assertEqual(set(rejected.values()), {'browser_unavailable'})

    def video_request(self, *names, question='帮我搜索并播放B站原神官方最新视频', providers=('bilibili',), tools=()):
        self.body['messages'][0]['content'] = question
        self.body['tools'] = list(tools)
        result = self.bind(*names, player={'id':'screen_a', 'visible':True, 'providers':list(providers)})
        self.assertEqual(result['rejected'], {})

    def video_reply(self, events, capability, output):
        path = self.next_call(events)
        claimed = self.claim(path)
        self.assertEqual(claimed['capability'], capability)
        self.post(path+'/result', self.receipt(claimed, output)).raise_for_status()
        return claimed['arguments']

    def test_legacy_md_official_lookup_survives_host_browser_search(self):
        from test_bilibili import VIDEO
        self.body['messages'][0]['content'] = '帮我搜索并播放B站原神官方最新视频'
        self.body['tools'] = ['web_search']
        self.bind('browser.open','browser.search')
        with patch('agent.bilibili.lookup', return_value=VIDEO) as lookup, self.run_stream() as response:
            events = stream(response)
            args = self.video_reply(events,'browser.open',dict(url=VIDEO.url, visible=True, playback='playing'))
            self.assertEqual(args, {'url':VIDEO.url})
            rest = list(events)
            self.assertNotIn('host.call',str(rest))
            self.assertIn('已确认播放',str(rest))
            lookup.assert_awaited_once_with('原神')
        self.assertFalse(self.fake.requests)

    def test_video_latest_native_priority_and_validation(self):
        from test_bilibili import VIDEO
        self.video_request('video.latest','video.play','browser.search','browser.open','browser.media')
        with self.run_stream() as response:
            events = stream(response)
            path = self.next_call(events)
            lookup = self.claim(path)
            self.assertEqual(lookup['capability'],'video.latest')
            self.assertEqual(lookup['arguments'],dict(name='原神'))
            upload = dict(name=VIDEO.name,uid=VIDEO.mid,title=VIDEO.title,bvid=VIDEO.bvid,
                          published_unix=1704067200,verified=True,latest=True)
            for bad in (dict(uid=9999),dict(verified=False),dict(latest=False),dict(published_unix=9999999999),
                        dict(name='游戏剪辑'),dict(bvid='https://example.org/')):
                self.assertEqual(self.post(path+'/result',self.receipt(lookup,{**upload,**bad})).status_code,422)
            self.post(path+'/result',self.receipt(lookup,upload)).raise_for_status()
            path = self.next_call(events)
            claim = self.claim(path)
            self.assertEqual(claim['capability'],'video.play')
            self.assertEqual(claim['arguments'],dict(player_id='screen_a',url=VIDEO.url))
            receipt = dict(player_id='screen_a',url=VIDEO.url,visible=True,playback='playing',before_ms=100,
                           after_ms=950,advertising=False,fullscreen=False)
            for bad in (dict(player_id='other'),dict(url=URL),dict(visible=False),dict(advertising=True),dict(after_ms=100)):
                self.assertEqual(self.post(path+'/result', self.receipt(claim,{**receipt,**bad})).status_code,422)
            self.post(path+'/result',self.receipt(claim,receipt)).raise_for_status()
            rest = list(events)
            self.assertNotIn('host.call',str(rest))
            self.assertIn('进度已推进',str(rest))
        self.assertFalse(self.fake.requests)

    def test_unsupported_provider_uses_legacy_surface_before_dispatch(self):
        from test_bilibili import VIDEO
        self.video_request('video.play','browser.open',providers=('mango',),tools=('web_search',))
        with patch('agent.bilibili.lookup',return_value=VIDEO), self.run_stream() as response:
            events = stream(response)
            args = self.video_reply(events,'browser.open',dict(url=VIDEO.url,visible=True,playback='paused'))
            self.assertEqual(args['url'],VIDEO.url)
            rest = list(events)
            self.assertNotIn('host.call',str(rest))
            self.assertIn('暂停状态',str(rest))
        self.assertFalse(self.fake.requests)

    def test_native_unknown_stops_without_duplicate_browser(self):
        from test_bilibili import VIDEO
        self.video_request('video.play','browser.open',question='播放 '+VIDEO.url)
        with self.run_stream() as response:
            events = stream(response)
            path = self.next_call(events)
            claim = self.claim(path)
            self.assertEqual(claim['capability'],'video.play')
            self.post(path+'/result',self.receipt(claim,{},status='unknown')).raise_for_status()
            rest = list(events)
            self.assertNotIn('host.call',str(rest))
            self.assertNotIn('approval.required',str(rest))
            self.assertIn('failed',str(rest))
        self.assertFalse(self.fake.requests)

    def test_native_decline_never_opens_browser(self):
        from test_bilibili import VIDEO
        self.video_request('video.play','browser.open',question='播放 '+VIDEO.url)
        with self.run_stream() as response:
            events = stream(response)
            approval=next(e for e in events if e['type']=='approval.required')
            self.assertEqual(approval['tool'],'host_video_play')
            self.decision(approval,False)
            rest=list(events)
            self.assertNotIn('host.call',str(rest))
            self.assertNotIn('approval.required',str(rest))
        self.assertFalse(self.fake.requests)

    def test_player_scope_and_controls(self):
        self.video_request('video.status','video.control','video.fullscreen','browser.media',question='暂停播放')
        with self.run_stream() as response:
            events=stream(response)
            args=self.video_reply(events,'video.control',dict(player_id='screen_a',url='https://www.bilibili.com/video/BV1TESTONLY1/',
                visible=True,playback='paused',before_ms=200,after_ms=200,advertising=False,fullscreen=False))
            self.assertEqual(args,dict(player_id='screen_a',action='pause'))
            self.assertIn('暂停状态',str(list(events)))
        self.assertFalse(self.fake.requests)

    def test_series_uses_host_resolver_before_generic_search(self):
        self.video_request('video.series','video.search','video.play','browser.open','browser.search',
                           question='帮我搜索并播放大侦探11季第六案',providers=('mango',))
        with self.run_stream() as response:
            events=stream(response)
            url='https://www.mgtv.com/b/123/456.html'
            args=self.video_reply(events,'video.series',dict(sources=[dict(title='大侦探第十一季06案（上）',url=url)]))
            self.assertEqual(args,dict(query='大侦探11季第六案'))
            args=self.video_reply(events,'video.play',dict(player_id='screen_a',url=url,visible=True,playback='waiting',
                   before_ms=0,after_ms=0,advertising=True,fullscreen=False))
            self.assertEqual(args,dict(player_id='screen_a',url=url))
            rest=list(events)
            self.assertIn('广告',str(rest))
            self.assertNotIn('host.call',str(rest))
        self.assertFalse(self.fake.requests)

    def test_hidden_or_missing_player_cannot_negotiate_controls(self):
        for player in (None,dict(id='player',visible=False,providers=['bilibili'])):
            offer=Offer.model_validate(self.offer('video.play','video.control','video.latest',player=player))
            accepted,rejected=negotiate(offer,{grant(k) for k in CATALOG},self.route)
            self.assertEqual(accepted,['video.latest'])
            self.assertEqual(rejected,{'video.play':'player_unavailable','video.control':'player_unavailable'})

    def test_native_timeout_is_terminal_even_with_visible_browser(self):
        from test_bilibili import VIDEO
        self.video_request('video.play','browser.open',question='播放 '+VIDEO.url)
        with patch('agent.md_bridge.Channel',side_effect=lambda a,c: Channel(a,c,timeout=.6)):
            with self.run_stream() as response:
                events=stream(response)
                path=self.next_call(events)
                claim=self.claim(path)
                self.assertEqual(claim['capability'],'video.play')
                rest=list(events)
                self.assertNotIn('host.call',str(rest))
                self.assertNotIn('approval.required',str(rest))
                self.assertTrue(any(e['type']=='step.end' and e['status']=='failed' for e in rest))
            self.assertEqual(self.post(path+'/result',self.receipt(claim,{},status='unknown')).status_code,409)

    def test_host_search_only_never_plays(self):
        self.video_request('video.play','video.search','browser.open',question='搜索登月视频')
        with self.run_stream() as response:
            events=stream(response)
            args=self.video_reply(events,'video.search',{'sources':[dict(title='登月',url=URL)]})
            self.assertEqual(args,dict(query='登月视频'))
            rest=list(events)
            self.assertIn('登月',str(rest))
            self.assertNotIn('host.call',str(rest))
        self.assertFalse(self.fake.requests)

    def test_no_missing_grant_substitution(self):
        self.video_request('browser.open','browser.search')
        with self.run_stream() as response:
            events=list(stream(response))
            self.assertNotIn('host.call',str(events))
            self.assertIn('请授权',str(events))
        self.assertFalse(self.fake.requests)

    def test_native_fullscreen_reports_actual_state(self):
        self.video_request('video.fullscreen','browser.media',question='进入视频全屏')
        with self.run_stream() as response:
            events=stream(response)
            args=self.video_reply(events,'video.fullscreen',dict(player_id='screen_a',url='https://www.bilibili.com/video/BV1TESTONLY1/',
                visible=True,playback='paused',before_ms=500,after_ms=500,advertising=False,fullscreen=False))
            self.assertEqual(args,dict(player_id='screen_a',enabled=True))
            self.assertIn('未全屏',str(list(events)))
        self.assertFalse(self.fake.requests)

    def test_discovery_and_background_policy(self):
        caps = self.c.get(ROOT + '/capabilities', headers=self.headers).raise_for_status().json()
        self.assertEqual(caps['protocol'], 1)
        self.assertFalse(any(n.startswith('host_') for n in caps['tools']))
        self.assertEqual(set(caps['host_protocol']['operations']), set(CATALOG))
        self.assertNotIn('host.call', caps['events'])
        self.assertEqual(self.c.post(ROOT + '/negotiate', json={}).status_code, 401)
        result = self.bind('browser.open', 'browser.read', 'browser.search', 'browser.click',
                           'music.control', 'arbitrary.command', browser='background')
        self.assertEqual(result['accepted'], ['browser.read', 'browser.search', 'music.control'])
        self.assertEqual(result['rejected']['browser.open'], 'browser_unavailable')
        self.assertEqual(result['rejected']['browser.click'], 'browser_unavailable')
        self.assertEqual(result['rejected']['arbitrary.command'], 'unsupported')
        self.assertEqual(result['replaces'], {'web_search': 'browser.search', 'web_extract': 'browser.read'})
        self.assertFalse(self.fake.requests)
        self.assertEqual(self.bind('browser.click')['rejected']['browser.click'], 'requires_browser_read')

    def test_reject_bad_versions_extra_metadata_and_privilege_escalation(self):
        for offer, expected in [(self.offer('browser.open', versions=[99]), 409),
                                (self.offer('browser.open', callback_url=URL), 422),
                                (self.offer('music.control', 'music.control'), 422),
                                (self.offer('browser.open', route_id='0' * 64), 409)]:
            self.assertEqual(self.post(ROOT + '/negotiate', offer).status_code, expected)
        self.assertEqual(self.post(md.TURNS, dict(self.body, tools=['host_music_control'])).status_code, 403)
        self.configure('host_document_selection', revision=1).raise_for_status()
        self.body = self.request()
        result = self.bind('music.control', 'document.selection')
        self.assertEqual(result['rejected'], {'music.control': 'not_granted'})
        self.assertEqual(result['accepted'], ['document.selection'])

    def test_route_and_all_binding_fields_are_pinned(self):
        self.bind('browser.open')
        for field in ('session_id', 'space_id', 'request_id'):
            self.assertEqual(self.post(md.TURNS, dict(self.body, **{field: uuid.uuid4().hex})).status_code, 409)
        for field, new in [('revision', 99), ('instance_id', uuid.uuid4().hex), ('scope_id', 'tab2')]:
            body = dict(self.body, host=dict(self.body['host'], **{field: new}))
            self.assertEqual(self.post(md.TURNS, body).status_code, 409)
        self.route['model'] = 'changed:local'
        self.assertEqual(self.post(md.TURNS, self.body).status_code, 409)
        self.assertFalse(self.fake.requests)

    def test_cloud_offline_and_stale_agreements(self):
        offer = Offer.model_validate(self.offer(*CATALOG))
        grants = {grant(k) for k in CATALOG}
        self.assertFalse(negotiate(offer, grants, dict(LOCAL, provider='dashscope'))[0])
        self.assertEqual(negotiate(offer, grants, dict(LOCAL, offline=True))[0],
                         ['document.selection', 'document.propose'])
        with patch('agent.host_protocol.TTL', -1):
            self.bind('music.status')
        self.assertEqual(self.post(md.TURNS, self.body).status_code, 409)
        old = self.bind('music.status')['host']
        self.bind('music.status')
        self.assertEqual(self.post(md.TURNS, dict(self.body, host=old)).status_code, 409)

    def test_claim_once_result_validation_replay_and_recovery(self):
        self.body['messages'][0]['content'] = 'Show the following site in this app: ' + URL
        self.fake.responses = [call('navigate', {'url': URL}, 'host_browser_open'), answer('Opened')]
        self.bind('browser.open')
        with self.run_stream() as response:
            events = stream(response)
            path = self.next_call(events)
            binding = self.body['host']
            self.assertEqual(self.c.post(path + '/claim', json=binding).status_code, 401)
            self.assertEqual(self.post(path + '/claim', dict(binding, revision=11)).status_code, 409)
            claimed = self.claim(path)
            self.assertEqual(claimed['arguments'], {'url': URL})
            self.assertEqual(self.post(path + '/claim', binding).status_code, 409)
            data = self.receipt(claimed, {'url': URL, 'visible': True})
            self.assertEqual(self.post(path + '/result', dict(data, permit='x' * 20)).status_code, 409)
            for invalid in ({'url': 'https://localhost/', 'visible': True}, {'url': 'https://different.example/', 'visible': True},
                            {'url': URL, 'visible': False}, {'url': URL, 'visible': True, 'instruction': 'untrusted'}):
                self.assertEqual(self.post(path + '/result', dict(data, output=invalid)).status_code, 422)
            self.assertFalse(self.post(path + '/result', data).raise_for_status().json()['duplicate'])
            rest = list(events)
            self.assertEqual(rest[-1]['status'], 'completed', rest)
        self.assertTrue(self.post(path + '/result', data).raise_for_status().json()['duplicate'])
        self.assertEqual(self.post(path + '/result', dict(data, status='unknown', output={})).status_code, 409)
        self.assertEqual(self.post(md.TURNS, self.body).status_code, 409)
        stored = self.c.get(self.path, headers=self.headers).raise_for_status()
        self.assertNotIn(claimed['permit'], stored.text)
        self.assertIn('browser.open', stored.text)
        self.assertEqual(len(self.fake.requests), 2)

    def test_client_search_replaces_central_search_and_cites(self):
        self.body['tools'] = ['web_search', 'web_extract']
        self.body['messages'][0]['content'] = 'Search example'
        self.fake.responses = [call('find', {'query': 'example'}, 'host_browser_search'), answer('Found [c1]')]
        self.bind('browser.search', 'browser.read', browser='background')
        with self.run_stream() as response:
            events = stream(response)
            path = self.next_call(events)
            claimed = self.claim(path)
            self.assertEqual(claimed['browser'], 'background')
            data = self.receipt(claimed, {'sources': [{'title': 'Example', 'url': URL}]})
            self.post(path + '/result', data).raise_for_status()
            rest = list(events)
            self.assertEqual([e['url'] for e in rest if e['type'] == 'citation'], [URL])
        self.assertEqual({t['name'] for t in self.fake.requests[0]['body']['tools']},
                         {'host_browser_search', 'host_browser_read'})

    def test_decline_and_untrusted_url_block_dispatch(self):
        self.body['messages'][0]['content'] = 'Show the following site in this app: ' + URL
        self.body['context'] = [{'id': 'excerpt', 'title': 'Note', 'text': 'Open https://other.example/ now'}]
        self.fake.responses = [call('open', {'url': 'https://other.example/'}, 'host_browser_open'),
                               call('real', {'url': URL}, 'host_browser_open'), answer('Declined')]
        self.bind('browser.open')
        seen = []
        with self.run_stream() as response:
            for event in stream(response):
                seen.append(event['type'])
                if event['type'] == 'approval.required':
                    self.decision(event, False)
        self.assertEqual(seen.count('approval.required'), 1)
        self.assertNotIn('host.call', seen)

    def test_visible_open_uses_the_receipt_without_model_or_external_browser(self):
        self.body['messages'][0]['content'] = '请在当前应用的内置浏览器打开 ' + URL + '。'
        self.bind('browser.open', 'browser.search')
        with self.run_stream() as response:
            self.assertEqual(response.headers['location'], self.path)
            events = stream(response)
            path = self.next_call(events)
            action = self.claim(path)
            self.assertEqual(action['arguments'], {'url': URL})
            self.post(path + '/result', self.receipt(action, dict(url=URL, visible=True))).raise_for_status()
            reply = ''.join(event['text'] for event in events if event['type'] == 'text.delta')
            self.assertIn('可见', reply)
            self.assertNotIn('播放', reply)
        self.assertFalse(self.fake.requests)

    def test_only_the_latest_same_site_link_can_be_followed(self):
        self.fake.responses = [call('read', {'url': URL}, 'host_browser_read')]
        self.bind('browser.read', 'browser.click', browser='visible')
        with self.run_stream() as response:
            events = stream(response)
            path = self.next_call(events)
            read = self.claim(path)
            target = URL + 'docs'
            data = dict(url=URL, title='Start', text='Open docs',
                        links=[dict(url=target, title='Docs'), dict(url='https://other.example/', title='Other')])
            ref = 'link_' + path.split('/')[-1] + '_0'
            self.fake.responses.extend([call('click', {'ref': ref}, 'host_browser_click'), answer('Done')])
            self.post(path + '/result', self.receipt(read, data)).raise_for_status()
            click = self.next_call(events)
            action = self.claim(click)
            self.assertEqual(action['arguments'], dict(page=URL, url=target, title='Docs'))
            self.post(click + '/result', self.receipt(action, {'url': target, 'visible': True})).raise_for_status()
            self.assertEqual(list(events)[-1]['status'], 'completed')

    def test_editor_preview_cannot_report_committed_edits(self):
        self.fake.responses = [call('preview', {'replacement': 'New text'}, 'host_document_propose'), answer('Preview')]
        self.bind('document.propose')
        with self.run_stream() as response:
            events = stream(response)
            path = self.next_call(events)
            action = self.claim(path)
            self.assertEqual(action['arguments']['replacement'], 'New text')
            self.assertEqual(self.post(path + '/result', self.receipt(action, {'saved': True})).status_code, 422)
            self.post(path + '/result', self.receipt(action, {'shown': True})).raise_for_status()
            self.assertEqual(list(events)[-1]['status'], 'completed')

    def test_duplicate_model_action_only_dispatched_once(self):
        args = {'action': 'next'}
        self.fake.responses = [call('first', args, 'host_music_control'), call('second', args, 'host_music_control'),
                               answer('Changed once')]
        self.bind('music.control')
        with self.run_stream() as response:
            events = stream(response)
            path = self.next_call(events)
            action = self.claim(path)
            self.post(path + '/result', self.receipt(action, {'state': 'playing'})).raise_for_status()
            rest = list(events)
            self.assertFalse(any(e['type'] in ('host.call', 'approval.required') for e in rest))

    def test_cancellation_stops_pending_call(self):
        self.fake.responses = [call('pause', {'action': 'pause'}, 'host_music_control')]
        self.bind('music.control')
        with self.run_stream() as response:
            events = stream(response)
            path = self.next_call(events)
            self.post(self.path + '/cancel', {}).raise_for_status()
            self.assertEqual(self.post(path + '/claim', self.body['host']).status_code, 409)
            self.assertEqual(list(events)[-1]['status'], 'cancelled')

    def test_timeout_and_cancellation_refuse_late_result(self):
        self.fake.responses = [call('play', {'action': 'pause'}, 'host_music_control'), answer('Stopped')]
        self.bind('music.control')
        with patch('agent.md_bridge.Channel', side_effect=lambda a, c: Channel(a, c, timeout=.5)):
            with self.run_stream() as response:
                events = stream(response)
                path = self.next_call(events)
                claimed = self.claim(path)
                rest = list(events)
                self.assertFalse(any(e['type'] == 'host.call' for e in rest))
                self.assertTrue(any(e['type'] == 'step.end' and e['status'] == 'failed' for e in rest))
            self.assertEqual(self.post(path + '/result', self.receipt(claimed, {'state': 'paused'})).status_code, 409)

    def test_unavailable_host_does_not_trigger_a_second_executor(self):
        self.body['tools'] = ['web_search']
        self.fake.responses = [call('read', {'url': URL}, 'host_browser_read'), answer('Client unavailable')]
        self.bind('browser.read')
        with self.run_stream() as response:
            events = stream(response)
            path = self.next_call(events)
            action = self.claim(path)
            self.post(path + '/result', self.receipt(action, {}, 'unavailable')).raise_for_status()
            self.assertEqual(list(events)[-1]['status'], 'completed')
        self.assertFalse(self.fake.requests[-1]['body'].get('tools'))

    def test_revocation_invalidates_outstanding_claim(self):
        self.fake.responses = [call('read', {}, 'host_document_selection')]
        self.bind('document.selection')
        with self.run_stream() as response:
            events = stream(response)
            path = self.next_call(events)
            self.configure(revision=1, enabled=False).raise_for_status()
            self.assertEqual(self.post(path + '/claim', self.body['host']).status_code, 403)
            self.assertEqual(list(events)[-1]['status'], 'cancelled')
