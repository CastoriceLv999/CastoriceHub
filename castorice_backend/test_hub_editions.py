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
    import check_service
    import package_hub as release
    import sign_release as signing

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

    def test_release_channel_and_signed_package_identity(self):
        # Synthetic byte payloads and an ephemeral test identity only.
        key = signing.Ed25519PrivateKey.generate()
        payload, art = release.payload(self.stage), release.portraits(self.source)
        for version, channel in [('1.7.0', 'stable'), ('1.7.0-preview.19', 'preview')]:
            with self.subTest(version=version), patch.object(release, 'VERSION', version):
                for edition in ('Lite', 'Full'):
                    release.package(self.root, payload, edition, art)
                signing.sign(self.root, version, key)
                signing.verify(self.root, version, key.public_key())
                index = self.root / 'index.json'
                data = json.loads(index.read_bytes())
                self.assertEqual(data['channel'], channel)
                data['channel'] = 'preview' if channel == 'stable' else 'stable'
                raw = json.dumps(data).encode()
                index.write_bytes(raw)
                (self.root / 'index.json.sig').write_bytes(base64.b64encode(key.sign(signing.DOMAIN + raw)))
                with self.assertRaisesRegex(ValueError, 'channel'):
                    signing.verify(self.root, version, key.public_key())

    def test_package_acceptance_keeps_release_separate_from_temp_data(self):
        with (patch.object(sys, 'argv', ['check_service', '--release', str(self.root)]),
              patch.object(check_service, 'VERSION', '1.7.0-preview.19'),
              patch.object(check_service.subprocess, 'run') as run):
            check_service.main()
        env = run.call_args.kwargs['env']
        self.assertEqual(Path(env['CASTORICE_TEST_RELEASE']), self.root.resolve())
        self.assertNotEqual(env['CASTORICE_DATA_DIR'], env['CASTORICE_TEST_RELEASE'])
        self.assertEqual(env['CASTORICE_TEST_CHANNEL'], 'preview')
        self.assertEqual(env['CASTORICE_TEST_VERSION'], '1.7.0-preview.19')

    def test_invalid_release_versions(self):
        for version in ('01.7.0', '1.7', '1.7.0-rc.1', '1.7.0-preview.0',
                        '1.7.0-preview.01', '1.7.0-preview.1000000', '1.7.0-preview.1/other'):
            with self.subTest(version=version), self.assertRaises(ValueError):
                signing.release_channel(version)

    def test_sensitive_files_rejected(self):
        (self.stage / '_internal' / 'settings.json').write_bytes(b'{}')
        with self.assertRaises(ValueError):
            release.payload(self.stage)
