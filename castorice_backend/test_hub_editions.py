"""Use synthetic staging trees. The test suite does not depend on local artwork."""
import base64
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from agent.team import ACTORS
from agent.team_profiles import Profiles

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1] / 'scripts'), *sys.path]):
    import package_hub as release

GIF = base64.b64decode('R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==')


class EditionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.stage = self.root / 'stage'
        for name in ['CastoriceHub.exe', '_internal/core', 'web/index.html', 'web/assets/app.js',
                     'web/pdfjs/font', 'web/avatars/team/Robin.gif', 'team/extra.gif', 'hub.log']:
            file = self.stage / name
            file.parent.mkdir(exist_ok=True, parents=True)
            file.write_bytes(b'stub')
        self.source = self.root / 'art'
        self.source.mkdir()
        for name in ACTORS.values():
            (self.source / (name + '.gif')).write_bytes(GIF)

    def test_standalone_editions_share_the_runtime_and_keep_art_outside_web(self):
        payload = release.payload(self.stage)
        self.assertEqual(len(payload), 5)
        art = release.portraits(self.source)
        for edition in ('Lite', 'Full'):
            archive = release.package(self.root, payload, edition, art)
            with zipfile.ZipFile(archive) as z:
                self.assertIsNone(z.testzip())
                z.extractall(self.root)
            app = self.root / ('CastoriceHub-' + edition)
            metadata = json.loads((app / 'hub.json').read_text())
            self.assertEqual(metadata['edition'], edition.lower())
            self.assertEqual((app / metadata['entrypoint']).read_bytes(), b'stub')
            self.assertFalse(list((app / 'web').rglob('*.gif')))
            with patch.object(sys, 'frozen', True, create=True), patch.object(sys, 'executable', str(app / 'CastoriceHub.exe')), \
                    patch.dict('os.environ', CASTORICE_WEB_DIR=str(app / 'web' / '..' / 'web')):
                store = Profiles.default(self.root / 'user')
                cards = store.catalog()['cards']
                self.assertEqual(len(cards), 7)
                self.assertEqual(sum(bool(c['avatar']) for c in cards), 7 if edition == 'Full' else 0)
                self.assertEqual(store.catalog()['bundled_avatars'], edition == 'Full')

    def test_invalid_or_missing_art_cannot_produce_a_partial_full_build(self):
        (self.source / 'Robin.gif').write_bytes(b'bad')
        with self.assertRaises(ValueError):
            release.portraits(self.source)
        with self.assertRaises(ValueError):
            release.package(self.root, release.payload(self.stage), 'Full', {})
        with self.assertRaises(FileNotFoundError):
            release.portraits(self.root / 'missing')

    def test_sensitive_files_rejected(self):
        (self.stage / '_internal' / 'settings.json').write_bytes(b'{}')
        with self.assertRaises(ValueError):
            release.payload(self.stage)
