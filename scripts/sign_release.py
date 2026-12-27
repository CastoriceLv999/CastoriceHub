"""Local Windows release signing. Never distribute the user's DPAPI-protected private key."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import zipfile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = ROOT / 'sdk/go/release.pub'
DOMAIN = b'CastoriceHub.release.v1\0'


def key_file():
    if os.name != 'nt':
        raise RuntimeError('Production signing requires Windows user DPAPI.')
    return Path(os.environ['LOCALAPPDATA']) / 'Castorice' / 'ReleaseSigning' / 'hub-ed25519.dpapi'


def key(create=False):
    from_path = str(ROOT / 'castorice_backend')
    sys.path.insert(0, from_path)
    try:
        from configuration import protect
    finally:
        sys.path.pop(0)
    path = key_file()
    if not path.exists() and create:
        if PUBLIC.exists():
            raise RuntimeError('A public key is already pinned. Restore the original signing identity.')
        path.parent.mkdir(parents=True, exist_ok=True)
        private = Ed25519PrivateKey.generate()
        ciphertext = protect(base64.b64encode(private.private_bytes_raw()).decode())
        with path.open('x', encoding='ascii') as f:
            f.write(ciphertext)
    if not path.is_file():
        raise RuntimeError('Missing local signing identity.')
    raw = protect(path.read_text('ascii'), True)
    private = Ed25519PrivateKey.from_private_bytes(base64.b64decode(raw, validate=True))
    public = private.public_key().public_bytes_raw()
    if create and not PUBLIC.exists():
        PUBLIC.parent.mkdir(parents=True, exist_ok=True)
        with PUBLIC.open('x', encoding='ascii') as f:
            f.write(public.hex() + '\n')
    if bytes.fromhex(PUBLIC.read_text('ascii')) != public:
        raise RuntimeError('The pinned public key and current signing identity differ.')
    return private


def sha(data):
    return hashlib.sha256(data).hexdigest()


def target(archive, version, edition):
    root = 'CastoriceHub-' + edition + '/'
    with zipfile.ZipFile(archive) as z:
        names = z.namelist()
        if len(set(names)) != len(names) or any(not n.startswith(root) for n in names):
            raise ValueError('Unexpected or repeated entry')
        raw = z.read(root + 'hub.json')
        info = json.loads(raw)
        if (info['service'], info['version'], info['edition'], info['entrypoint'], info['platform'],
                info['package_schema']) != ('castorice-agent', version, edition.lower(), 'CastoriceHub.exe', 'windows-x64', 1):
            raise ValueError('Incorrect package identity')
        expected = info['files']
        if set(names) != {root + name for name in expected} | {root + 'hub.json'}:
            raise ValueError('Inventory mismatch')
        for name, digest in expected.items():
            if sha(z.read(root + name)) != digest:
                raise ValueError('Incorrect package member digest')
        expanded = sum(f.file_size for f in z.infolist())
    with archive.open('rb') as f:
        digest = hashlib.file_digest(f, 'sha256').hexdigest()
    return dict(name=archive.name, edition=edition.lower(), bytes=archive.stat().st_size,
                expanded_bytes=expanded, sha256=digest, manifest_sha256=sha(raw))


def release_channel(version):
    number = r'(?:0|[1-9][0-9]{0,5})'
    parsed = re.fullmatch(rf'{number}\.{number}\.{number}(-preview\.[1-9][0-9]{{0,5}})?', version)
    if not parsed:
        raise ValueError('Expected x.y.z or x.y.z-preview.N')
    return 'preview' if parsed[1] else 'stable'


def sign(folder, version, private, now=None):
    channel = release_channel(version)
    now = int(time.time()) if now is None else now
    targets = [target(folder / f'CastoriceHub-{version}-{edition}-win-x64.zip', version, edition)
               for edition in ('Lite', 'Full')]
    data = dict(schema=1, service='castorice-agent', channel=channel, platform='windows-x64',
                version=version, protocol_min=1, protocol_max=1, published=now, expires=now + 90*86400,
                key_id=sha(private.public_key().public_bytes_raw()), targets=targets)
    raw = (json.dumps(data, indent=2, sort_keys=True) + '\n').encode()
    signature = private.sign(DOMAIN + raw)
    private.public_key().verify(signature, DOMAIN + raw)
    for name, content in [('index.json.sig', base64.b64encode(signature)), ('index.json', raw)]:
        out = folder / name
        tmp = out.with_name(name + '.tmp')
        tmp.write_bytes(content)
        tmp.replace(out)
    print('Signed', version, 'editions:', len(targets), 'public key id:', data['key_id'])


def verify(folder, version, public):
    channel = release_channel(version)
    raw = (folder / 'index.json').read_bytes()
    public.verify(base64.b64decode((folder / 'index.json.sig').read_bytes(), validate=True), DOMAIN + raw)
    meta = json.loads(raw)
    if (meta['schema'] != 1 or meta['service'] != 'castorice-agent' or meta['platform'] != 'windows-x64'
            or meta['protocol_min'] != 1 or meta['protocol_max'] < 1
            or meta['key_id'] != sha(public.public_bytes_raw())
            or meta['version'] != version or meta['channel'] != channel
            or not 0 < meta['published'] <= time.time() < meta['expires'] <= meta['published'] + 90 * 86400):
        raise ValueError('Wrong release identity, channel or validity period')
    expected = [target(folder / f'CastoriceHub-{version}-{edition}-win-x64.zip', version, edition)
                for edition in ('Lite', 'Full')]
    if meta['targets'] != expected:
        raise ValueError('Package verification failed')
    print('Release signature and both file inventories verified.')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['init', 'sign', 'verify'])
    parser.add_argument('--directory', type=Path, help='Verify an existing release directory without signing it.')
    args = parser.parse_args()
    if args.directory is not None and args.action != 'verify':
        parser.error('--directory applies to verify only')
    if args.action == 'init':
        print('DPAPI identity ready. Public key id:', sha(key(True).public_key().public_bytes_raw()))
        return
    from package_hub import BUILD, VERSION
    release_channel(VERSION)
    folder = args.directory or BUILD / 'releases' / VERSION
    if args.action == 'sign':
        sign(folder, VERSION, key())
    else:
        pub = Ed25519PublicKey.from_public_bytes(bytes.fromhex(PUBLIC.read_text('ascii')))
        verify(folder, VERSION, pub)


if __name__ == '__main__':
    main()
