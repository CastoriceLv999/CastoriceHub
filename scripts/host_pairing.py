"""Reference client for automatic local discovery, pairing and reconnection."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import httpx

ROOTS = ('http://127.0.0.1:18573/api/v1/host', 'http://127.0.0.1:8000/api/v1/host')


def _client(root):
    u = urlsplit(root)
    if not u.port or root != f'http://127.0.0.1:{u.port}/api/v1/host':
        raise ValueError('Expected an exact IPv4 loopback host endpoint.')
    return httpx.Client(base_url=root + '/', trust_env=False, follow_redirects=False, timeout=2)


def discover(roots=ROOTS):
    """Probe known loopback endpoints only, never presenting a credential."""
    hubs = {}
    for root in roots:
        with _client(root) as client:
            try:
                data = client.get('discovery').raise_for_status().json()
                if (isinstance(data, dict) and data.get('service') == 'castorice-agent'
                        and data.get('pairing_version') == 1 and data.get('protocol') == 1
                        and re.fullmatch('[0-9a-f]{32}', str(data.get('hub_id', '')))):
                    hubs[root] = data['hub_id']
            except (httpx.HTTPError, ValueError):
                continue
    return hubs


def _protect(value, decrypt=False):
    if os.name != 'nt':
        raise RuntimeError('Use your OS credential store. This sample only saves on Windows.')
    backend = str(Path(__file__).resolve().parents[1] / 'castorice_backend')
    sys.path.insert(0, backend)
    try:
        from configuration import protect
        return protect(value, decrypt)
    finally:
        sys.path.remove(backend)


@dataclass(frozen=True)
class Link:
    root: str
    hub_id: str
    client_id: str
    pairing_id: str
    secret: str = field(repr=False)

    def verify(self):
        """Check the pinned hub before the first bearer request on each connection."""
        nonce = secrets.token_hex(32)
        with _client(self.root) as client:
            response = client.post('pairings/proof', json=dict(pairing_id=self.pairing_id, nonce=nonce))
            if response.status_code == 401:
                raise PermissionError('Pairing revoked or unknown. Pair again explicitly.')
            proof = response.raise_for_status().json()['proof']
        key = hashlib.sha256(self.secret.encode()).digest()
        data = f'castorice-hub-v1:{self.hub_id}:{self.pairing_id}:{nonce}'
        expected = hmac.digest(key, data.encode(), 'sha256').hex()
        if not isinstance(proof, str) or not hmac.compare_digest(expected, proof):
            raise PermissionError('Hub verification failed. Do not send the credential.')
        return 'cst1.' + self.pairing_id + '.' + self.secret

    def save(self, path):
        encrypted = _protect(json.dumps(asdict(self)))
        path.parent.mkdir(exist_ok=True, parents=True)
        temporary = path.with_suffix('.' + secrets.token_hex(8) + '.tmp')
        temporary.write_text(encrypted, encoding='ascii')
        temporary.replace(path)

    @classmethod
    def load(cls, path):
        return cls(**json.loads(_protect(path.read_text(encoding='ascii'), True)))


def pair(root, hub_id, client_id, tools, display):
    """display(code, expires_in) should present the code on the original client."""
    secret = secrets.token_urlsafe(32)
    with _client(root) as client:
        response = client.post('pairings/start', json={
            'hub_id': hub_id, 'client_id': client_id, 'tools': tools,
            'verifier': hashlib.sha256(secret.encode()).hexdigest(),
        })
        if response.status_code == 409:
            raise PermissionError('Pairing pending, hub changed or already paired. Check the Agent settings.')
        data = response.raise_for_status().json()
        if not re.fullmatch('[0-9]{6}', data['code']) or not re.fullmatch('[0-9a-f]{32}', data['pairing_id']):
            raise ValueError('Invalid pairing response.')
        ttl = min(180, int(data['expires_in']))
        deadline = time.monotonic() + ttl
        display(data['code'], ttl)
        while time.monotonic() < deadline:
            time.sleep(max(2, min(int(data['interval']), 10)))
            response = client.post('pairings/status', json={
                'ticket': data['ticket'], 'pairing_id': data['pairing_id']})
            if response.status_code == 429:
                continue
            if response.status_code == 410:
                break
            status = response.raise_for_status().json()['status']
            if status == 'approved':
                return Link(root, hub_id, client_id, data['pairing_id'], secret)
            if status != 'pending':
                raise PermissionError('Pairing declined.')
    raise TimeoutError('Pairing expired. Start again explicitly.')


def wake(executable):
    """Use only a caller-installed path. Discovery data must never select an executable."""
    file = Path(executable)
    if (not file.is_absolute() or file.name.lower() != 'castoricehub.exe' or not file.is_file()
            or str(file).startswith('\\\\')):
        raise ValueError('Expected a trusted absolute path to CastoriceHub.exe')
    subprocess.run([str(file), 'start'], cwd=file.parent, check=True, timeout=90,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


def connect(client_id, tools, path, display, roots=ROOTS, *, wait_seconds=0, executable=None):
    """Return a verified endpoint and token. Never silently switch hubs or replace a revoked pairing."""
    saved = Link.load(path) if path.exists() else None
    if saved and (saved.client_id != client_id or saved.root not in roots):
        raise ConnectionError('The saved client or endpoint differs. Verify the intended hub first.')
    deadline = time.monotonic() + min(60, max(0, wait_seconds))
    delay = .5
    while True:
        hubs = discover((saved.root,) if saved else roots)
        if not hubs and executable and ROOTS[0] in ((saved.root,) if saved else roots):
            wake(executable)
            executable = None
            continue
        if hubs or time.monotonic() >= deadline:
            break
        time.sleep(min(delay, max(0, deadline - time.monotonic())))
        delay = min(4, 2 * delay)
    if saved:
        if hubs.get(saved.root) != saved.hub_id:
            raise ConnectionError('Previously paired hub unavailable or changed. No credential was sent.')
        return saved.root, saved.verify()
    if not hubs:
        raise ConnectionError('No compatible Castorice hub running.')
    if len(hubs) != 1:
        raise RuntimeError('Multiple hubs found. Choose the intended endpoint with --root.')
    root, hub_id = next(iter(hubs.items()))
    link = pair(root, hub_id, client_id, tools, display)
    bearer = link.verify()
    link.save(path)
    return root, bearer
