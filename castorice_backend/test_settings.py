"""Offline configuration and routing tests. No cloud or video calls."""
import asyncio
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from PIL import Image

from configuration import MAX_FOLDERS, Configuration, protect, validate_url
from agent.windows_apps import Target
from settings_api import settings_router
from local_chat import chat_events, compatible_messages

class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.config = Configuration(self.root)
        self.assets = self.root / 'assets'
        self.assets.mkdir()
        self.app = FastAPI()
        self.app.include_router(settings_router(self.config, self.assets, lambda: None))
        self.client = TestClient(self.app)

    def tearDown(self):
        self.directory.cleanup()

    def test_credentials_encrypted_hidden_and_retained(self):
        data = self.config.public()
        data['connections'][0]['api_key'] = 'test-private-key-123'
        saved = self.config.save(data)
        self.assertNotIn('test-private-key-123', json.dumps(saved))
        self.assertNotIn('test-private-key-123', self.config.path.read_text(encoding='utf-8'))
        self.assertEqual(Configuration(self.root).connection('bailian')['api_key'], 'test-private-key-123')
        self.config.save(saved)
        self.assertEqual(self.config.connection('bailian')['api_key'], 'test-private-key-123')
        data=self.config.public()
        data['connections'][0]['clear_key']=True
        self.config.save(data)
        self.assertEqual(self.config.connection('bailian')['api_key'],'')

    def test_local_route_and_revision_conflict(self):
        data = self.config.public()
        data['modules']['chat'] = {'connection':'ollama','model':'qwen3.5:4b'}
        self.config.save(data)
        self.assertEqual(self.config.runtime('chat')['provider'], 'ollama')
        with self.assertRaises(HTTPException) as error:
            self.config.save(data)
        self.assertEqual(error.exception.status_code, 409)

    def test_unsupported_tools_not_accepted_as_working(self):
        data = self.config.public()
        data['modules']['image']['connection'] = 'ollama'
        with self.assertRaises(HTTPException):
            self.config.save(data)

    def test_bad_url_rejected(self):
        for address in ('file:///etc/passwd','http://example.com/v1','https://user:password@example.com','https://example.com?key=secret'):
            with self.assertRaises(HTTPException):
                validate_url(address)

    def test_remote_origin_cannot_read_or_write_settings(self):
        self.assertEqual(self.client.get('/api/settings',headers={'Origin':'https://untrusted.example'}).status_code,403)
        self.assertEqual(self.client.put('/api/settings',json=self.config.public(),headers={'Origin':'https://untrusted.example'}).status_code,403)

    def test_uploaded_avatar_validated_and_retained(self):
        stream=io.BytesIO()
        Image.new('RGBA',(8,8),(255,0,0,120)).save(stream,'PNG')
        response=self.client.post('/api/settings/asset?kind=avatar',files={'file':('avatar.png',stream.getvalue(),'image/png')})
        self.assertEqual(response.status_code,200)
        self.assertTrue((self.assets / response.json()['url'].split('/')[-1]).exists())
        self.assertEqual(self.client.post('/api/settings/asset?kind=avatar',files={'file':('fake.png',b'not-an-image')}).status_code,400)
        self.assertEqual(self.client.post('/api/settings/asset?kind=avatar',files={'file':('bad.svg',b'<svg/>')}).status_code,400)
        animated=io.BytesIO()
        frames=[Image.new('RGB',(8,8),color) for color in ('red','blue')]
        frames[0].save(animated,'GIF',save_all=True,append_images=frames[1:],duration=100,loop=0)
        response=self.client.post('/api/settings/asset?kind=avatar',files={'file':('animated.gif',animated.getvalue(),'image/gif')})
        self.assertEqual(response.status_code,200)
        self.assertEqual((self.assets / response.json()['url'].split('/')[-1]).read_bytes(),animated.getvalue())

    def test_cost_caps_default_validate_and_persist(self):
        data = self.config.public()
        self.assertEqual(data['budget'], {'turn_cost_cap': 10.0, 'daily_cost_cap': 50.0})
        for bad in (-1, 'ten', True, float('inf'), 100_001):
            invalid = self.config.public()
            invalid['budget']['daily_cost_cap'] = bad
            with self.assertRaises(HTTPException):
                self.config.save(invalid)
        data['budget'] = {'turn_cost_cap': 2.5, 'daily_cost_cap': 0, 'unknown': 1}
        saved = self.config.save(data)
        self.assertEqual(saved['budget'], {'turn_cost_cap': 2.5, 'daily_cost_cap': 0.0})
        self.assertEqual(Configuration(self.root).public()['budget'], {'turn_cost_cap': 2.5, 'daily_cost_cap': 0.0})
        older = Configuration(self.root).public()
        del older['budget']  # A client that does not know the caps keeps them.
        self.assertEqual(self.config.save(older)['budget']['turn_cost_cap'], 2.5)

    def test_agent_folders_validate_and_persist(self):
        data = self.config.public()
        self.assertEqual(data['folders'], [])
        granted = self.root / '资料'
        granted.mkdir()
        bad = ['relative\\folder', str(self.root / 'missing'), 'x' * 1001, 5, '', '   ', str(Path(self.root.anchor)), '//server/share']
        if os.name == 'nt':
            bad += ['\\\\server\\share', 'C:relative']
        for value in bad + [None]:
            invalid = self.config.public()
            invalid['folders'] = [value] if value is not None else 'not a list'
            with self.assertRaises(HTTPException, msg=repr(value)):
                self.config.save(invalid)
        too_many = self.config.public()
        too_many['folders'] = [str(granted)] * (MAX_FOLDERS + 1)
        with self.assertRaises(HTTPException):
            self.config.save(too_many)
        data['folders'] = [str(granted), str(granted) + os.sep, f'"{granted}"']
        self.assertEqual(self.config.save(data)['folders'], [str(granted)])
        self.assertEqual(Configuration(self.root).public()['folders'], [str(granted)])
        granted.rmdir()  # A folder granted earlier stays when it goes missing, so other settings can still be saved.
        self.assertEqual(self.config.save(self.config.public())['folders'], [str(granted)])
        older = self.config.public()
        del older['folders']  # A client that does not know the folders keeps them.
        self.assertEqual(self.config.save(older)['folders'], [str(granted)])
        cleared = self.config.public()
        cleared['folders'] = []
        self.assertEqual(self.config.save(cleared)['folders'], [])

    def test_desktop_grants_can_only_be_removed_in_settings(self):
        target = Target('Studio', str(self.root / 'Studio.exe'), 'app', identity=(7, 8))
        stale = self.config.public()
        self.assertTrue(self.config.grant_desktop(target))
        self.assertTrue(self.config.grant_desktop(target))
        self.assertEqual(self.client.put('/api/settings', json=stale).status_code, 409)
        current = self.client.get('/api/settings').json()
        self.assertEqual(len(current['desktop_grants']), 1)
        self.assertEqual(current['revision'], stale['revision'] + 1)
        entry = current['desktop_grants'][0]
        for forged in ({**entry, 'id': '0' * 64}, {**entry, 'location': 'other.exe'}, {'id': []}):
            result = self.client.put('/api/settings', json={**current, 'desktop_grants': [forged]})
            self.assertEqual(result.status_code, 400)
        current.pop('desktop_grants')
        saved = self.config.save(current)
        self.assertEqual(saved['desktop_grants'], [entry])
        self.assertEqual(self.client.put('/api/settings', json={**saved, 'desktop_grants': []}).status_code, 200)
        self.assertFalse(Configuration(self.root).desktop_allowed(target))

    def test_always_allow_adds_a_folder(self):
        data = self.config.public()
        data['connections'][0]['api_key'] = 'test-private-key-123'
        stale = self.config.save(data)  # A settings page still open from before.
        granted = self.root / '资料'
        granted.mkdir()
        self.assertTrue(self.config.grant_folder(str(granted)))
        self.assertTrue(self.config.grant_folder(str(granted) + os.sep))  # Already granted: nothing changes.
        self.assertEqual((self.config.public()['folders'], self.config.public()['revision']), ([str(granted)], stale['revision'] + 1))
        reloaded = Configuration(self.root)
        self.assertEqual((reloaded.public()['folders'], reloaded.connection('bailian')['api_key']), ([str(granted)], 'test-private-key-123'))
        self.assertNotIn('test-private-key-123', self.config.path.read_text(encoding='utf-8'))
        for bad in (str(self.root / 'missing'), str(Path(self.root.anchor)), 'relative', '//server/share'):
            self.assertFalse(self.config.grant_folder(bad), bad)
        with self.assertRaises(HTTPException) as error:  # Saving the stale page would drop the folder again.
            self.config.save(stale)
        self.assertEqual(error.exception.status_code, 409)
        with patch('configuration.MAX_FOLDERS', 3):  # A full list, kept small for the test.
            full = self.config.public()
            full['folders'] = [str(self.root / f'folder {index}') for index in range(3)]
            for folder in full['folders']:
                Path(folder).mkdir()
            self.config.save(full)
            self.assertFalse(self.config.grant_folder(str(granted)))
        self.assertEqual(self.config.public()['folders'], full['folders'])
        self.assertEqual(MAX_FOLDERS, 1000)

    def test_invalid_appearance_does_not_overwrite_config(self):
        data=self.config.public()
        data['appearance']['user_avatar']='https://remote.example/avatar.png'
        self.assertEqual(self.client.put('/api/settings',json=data).status_code,400)
        self.assertEqual(self.config.public()['revision'],0)

    def test_local_adapter_stream_and_search_rejection(self):
        route={'provider':'ollama','base_url':'http://localhost:11434','model':'qwen3.5:4b','api_key':''}
        messages=[{'role':'user','content':[{'text':'hello'}]}]
        transport=httpx.MockTransport(lambda request:httpx.Response(200,json={'capabilities':['completion']}) if request.url.path.endswith('/show') else httpx.Response(200,content=b'{"message":{"content":"ok"}}\n{"done":true}\n'))
        original=httpx.AsyncClient
        async def run():
            with patch('local_chat.httpx.AsyncClient', side_effect=lambda *a,**k: original(transport=transport)):
                return [event async for event in chat_events(route,messages,False,False)]
        self.assertEqual(asyncio.run(run())[0]['content'],'ok')
        async def denied():
            return [event async for event in chat_events(route,messages,False,True)]
        with self.assertRaises(HTTPException):
            asyncio.run(denied())

    def test_models_list_does_not_generate(self):
        paths=[]
        def reply(request):
            paths.append(request.url.path)
            return httpx.Response(200,json={'models':[{'name':'qwen3.5:4b','capabilities':['completion','tools']},{'name':'older:1b'}]})
        client=httpx.AsyncClient(transport=httpx.MockTransport(reply))
        with patch('settings_api.httpx.AsyncClient',return_value=client):
            response=self.client.post('/api/settings/models',json={'connection':'ollama'})
        # Capabilities pass through when Ollama lists them; an older Ollama lists none.
        self.assertEqual(response.json()['models'],[{'id':'qwen3.5:4b','capabilities':['completion','tools']},{'id':'older:1b'}])
        self.assertEqual(paths,['/api/tags'])

    def test_routes_of_removed_modules_are_dropped(self):
        # Settings saved while the unused image search modules existed still load and save.
        stored = json.loads(json.dumps(self.config.public()))
        stored['modules'].update({'search_image': {'connection': 'bailian', 'model': 'qwen3.8-max'},
                                  'image_search': {'connection': 'bailian', 'model': 'qwen3.8-max'}})
        self.config.path.write_text(json.dumps(stored, ensure_ascii=False), encoding='utf-8')
        reloaded = Configuration(self.root)
        self.assertEqual(list(reloaded.public()['modules']), ['chat', 'vision', 'document', 'embedding', 'agent', 'web_search', 'image', 'video'])
        self.assertEqual(reloaded.save(stored)['revision'], 1)
        self.assertNotIn('search_image', reloaded.path.read_text(encoding='utf-8'))

    def test_settings_name_each_modules_default_model(self):
        defaults=self.client.get('/api/settings').json()['default_models']
        self.assertEqual(defaults,{name:route['model'] for name,route in self.config.value['modules'].items()})
        self.assertIn('agent',defaults)

if __name__=='__main__':
    unittest.main()
