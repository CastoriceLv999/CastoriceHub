"""Offline tests: only the local app may use the API, and uploads never run as pages."""
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
import isolated_data  # noqa: F401  Before main: the tests get a data folder of their own.
import main


class LocalOriginOnly(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        for name, value in (('UPLOAD_DIR', root), ('FILE_INDEX', root / 'index.json'), ('file_store', {})):
            patcher = patch.object(main, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(main.app)

    def upload(self, headers):
        return self.client.post('/api/upload', headers=headers, files={'file': ('note.txt', b'sample')})

    def test_foreign_website_cannot_call_api(self):
        response = self.upload({'Origin': 'https://untrusted.example'})
        self.assertEqual(response.status_code, 403)
        self.assertNotIn('access-control-allow-origin', response.headers)
        self.assertEqual(main.file_store, {})

    @unittest.skipUnless(os.name == 'nt', 'Windows desktop integration')
    def test_desktop_tools_in_both_agent_registries_and_cross_origin_approval_blocked(self):
        tools = {t['name']: t for t in self.client.get('/api/v1/agent/protocol').json()['tools']}
        for name in ('search_apps', 'launch_app', 'open_folder', 'open_url', 'close_app'):
            self.assertTrue(tools[name]['default'])
            self.assertTrue(tools[name]['local'])
        self.assertFalse(tools['open_in_app_browser']['default'])
        self.assertTrue(tools['open_in_app_browser']['local'])
        self.assertTrue(tools['run_python']['default'])
        self.assertTrue(tools['run_python']['local'])
        self.assertFalse(tools['run_code']['default'])
        self.assertTrue(tools['run_host_code']['local'])
        self.assertFalse(tools['run_host_code']['default'])
        self.assertEqual(tools['run_host_code']['approval'], 'always')
        self.assertIn('powershell', tools['run_host_code']['languages'])
        response = self.client.post('/api/v1/agent/message/approvals/choice',
                                    headers={'Origin': 'https://untrusted.example'},
                                    json={'approved': True, 'target_index': 0})
        self.assertEqual(response.status_code, 403)

    def test_foreign_website_cannot_change_settings(self):
        for origin in ('https://untrusted.example', 'null', 'http://localhost:9999'):
            response = self.client.put('/api/settings', headers={'Origin': origin}, json={})
            self.assertEqual(response.status_code, 403, origin)

    def test_dns_rebinding_hostname_is_rejected(self):
        headers = {'Origin': 'http://rebind.example:18573', 'Host': 'rebind.example:18573'}
        self.assertEqual(self.upload(headers).status_code, 403)

    def test_local_app_origins_are_allowed(self):
        for headers in ({}, {'Origin': 'http://127.0.0.1:18573'}, {'Origin': 'http://localhost:5173'},
                        {'Origin': 'http://127.0.0.1:8000', 'Host': '127.0.0.1:8000'}):
            self.assertEqual(self.upload(headers).status_code, 200, headers)

    def test_uploaded_html_is_sandboxed(self):
        mount = next(route for route in main.app.routes if getattr(route, 'path', '') == '/uploads')
        page = Path(mount.app.directory) / f'test-{uuid.uuid4().hex}.html'
        page.write_text('<script>fetch("/api/settings")</script>', encoding='utf-8')
        self.addCleanup(page.unlink)
        response = self.client.get('/uploads/' + page.name)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['content-security-policy'], 'sandbox')
        self.assertEqual(response.headers['x-content-type-options'], 'nosniff')


if __name__ == '__main__':
    unittest.main()
