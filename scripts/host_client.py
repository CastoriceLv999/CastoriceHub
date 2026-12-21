"""Reference client for Castorice host protocol v1. Use --auto for Windows short-code pairing."""
from __future__ import annotations

import argparse
import getpass
import hashlib
import re
import json
import os
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx


class HostClient:
    """Keep this in a worker. UI dispatch, target pinning and local permissions belong to the caller."""

    def __init__(self, root, token, client_id, scope, handlers):
        u = urlsplit(root)
        if (u.hostname != '127.0.0.1' or not u.port or root != f'http://127.0.0.1:{u.port}/api/v1/host'
                or not token or not token.isascii() or not token.isprintable()):
            raise ValueError('Expected a loopback host endpoint and a pairing token.')
        self.client = httpx.Client(base_url=root + '/', trust_env=False, follow_redirects=False,
                                   headers={'Authorization': 'Bearer ' + token}, timeout=httpx.Timeout(120, read=900))
        self.client_id = client_id
        self.instance = uuid.uuid4().hex
        self.scope = scope
        self.handlers = dict(handlers)

    def close(self):
        self.client.close()

    def negotiate(self, space_id, session_id, browser='none'):
        info = self.client.get('capabilities').raise_for_status().json()
        if (info.get('protocol') != 1 or 1 not in info.get('host_protocol', {}).get('versions', [])
                or not info.get('configured') or not info.get('loopback') or info.get('provider') != 'ollama'):
            raise RuntimeError('A compatible paired local Agent is required.')
        scope_id, revision = self.scope()
        body = dict(versions=[1], client_id=self.client_id, instance_id=self.instance,
                    request_id=uuid.uuid4().hex, route_id=info['route_id'], space_id=space_id,
                    session_id=session_id, scope_id=scope_id, revision=revision,
                    browser=browser, capabilities=list(self.handlers))
        result = self.client.post('negotiate', json=body).raise_for_status().json()
        if (result['version'] != 1 or result['request_id'] != body['request_id']
                or result['route_id'] != info['route_id'] or result['rejected']
                or set(result['accepted']) != set(self.handlers) or not result.get('host')
                or any(result['host'][key] != body[key] for key in ('instance_id', 'scope_id', 'revision'))):
            raise RuntimeError('Required host operations unavailable. Check grants and target visibility.')
        return {k: body[k] for k in ('request_id', 'route_id', 'space_id', 'session_id')} | {'host': result['host']}

    def plan(self, space_id, session_id, tools, *, dispatch='auto'):
        """Prepare a hub-only request. Never add permissions to the caller's list."""
        info = self.client.get('capabilities').raise_for_status().json()
        policy = info.get('dispatch') or {}
        if policy.get('version') != 1 or dispatch not in ('auto', 'explicit'):
            raise ValueError('Independent application pairing and dispatch v1 required.')
        tools = list(tools)
        allowed = policy['auto_tools'] if dispatch == 'auto' else info['tools']
        if len(tools) != len(set(tools)) or not set(tools) <= set(allowed):
            raise ValueError('Requested tools are unavailable or not authorized.')
        return dict(route_id=info['route_id'], request_id=uuid.uuid4().hex, space_id=space_id,
                    session_id=session_id, dispatch=dispatch, tools=tools)

    def team(self, revision=None):
        headers = {'If-None-Match': '"' + revision + '"'} if revision else {}
        response = self.client.get('team', headers=headers)
        if response.status_code == 304:
            return None
        data = response.raise_for_status().json()
        if data.get('version') != 1:
            raise ValueError('Unsupported team protocol')
        return data

    def avatar(self, card):
        """Never forward a bearer to a URL taken from JSON."""
        asset = card.get('avatar')
        if not asset:
            return None
        key, digest = card['id'], asset['sha256']
        if not re.fullmatch(r'[a-z0-9-]{1,64}', key) or not re.fullmatch(r'[a-f0-9]{64}', digest):
            raise ValueError('Invalid portrait identity')
        data = bytearray()
        with self.client.stream('GET', f'team/avatars/{key}.gif?v={digest}') as response:
            response.raise_for_status()
            if response.headers.get('content-type') != 'image/gif':
                raise ValueError('Expected GIF')
            for chunk in response.iter_bytes():
                if len(data) + len(chunk) > 24 * 1024**2:
                    raise ValueError('Portrait too large')
                data.extend(chunk)
        if len(data) != asset['bytes'] or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError('Portrait changed')
        return bytes(data)

    def team_snapshot(self, request_id):
        path = 'turns/' + uuid.UUID(request_id).hex + '/team'
        return self.client.get(path).raise_for_status().json()

    def watch_team(self, request_id, cursor=None):
        """Run separately from ask(). A disconnected observer must never retry the turn POST."""
        key = uuid.UUID(request_id).hex
        headers = {'Accept': 'text/event-stream'}
        if cursor:
            headers['Last-Event-ID'] = cursor
        with self.client.stream('GET', 'turns/' + key + '/team/events', headers=headers) as response:
            response.raise_for_status()
            for line in response.iter_lines():
                if not line.startswith('data: '):
                    continue
                event = json.loads(line[6:])
                if event.get('request_id') != key or event.get('version') != 1:
                    raise ValueError('Unrelated team update')
                yield event

    def recover(self, request_id):
        return self.client.get('turns/' + uuid.UUID(request_id).hex).raise_for_status().json()

    def ask(self, ticket, question, approve, observe=lambda event: None):
        """Use one POST only. On transport failure the caller must query recover with the original ID."""
        path = 'turns/' + uuid.UUID(ticket['request_id']).hex
        binding = ticket.get('host')
        pinned = (binding['scope_id'], binding['revision']) if binding else self.scope()
        if self.scope() != pinned or (binding and binding['instance_id'] != self.instance):
            raise RuntimeError('Target changed before submission.')
        request = dict(ticket, messages=[dict(role='user', content=question)], thinking=False)
        request.setdefault('tools', [])
        approved, seen = set(), set()
        with self.client.stream('POST', 'turns', json=request) as response:
            response.raise_for_status()
            for line in response.iter_lines():
                if not line.startswith('data: '):
                    continue
                event = json.loads(line[6:])
                observe(event)
                if event['type'] == 'approval.required':
                    allowed = self.scope() == pinned and bool(approve(event))
                    self.client.post(path + '/approvals/' + event['approval_id'],
                                     json={'approved': allowed}).raise_for_status()
                    if allowed:
                        approved.add((event['step_id'], event['tool']))
                elif event['type'] == 'host.call':
                    key = event['capability']
                    identity = (event['step_id'], 'host_' + key.replace('.', '_'))
                    call_id = uuid.UUID(event['call_id']).hex
                    if (not binding or event['version'] != 1 or event['request_id'] != request['request_id']
                            or event['binding'] != binding or identity not in approved
                            or key not in self.handlers or call_id in seen or self.scope() != pinned):
                        self.client.post(path + '/cancel').raise_for_status()
                        raise RuntimeError('Stale or unapproved host dispatch.')
                    seen.add(call_id)
                    approved.remove(identity)
                    rpc = path + '/calls/' + call_id
                    claim = self.client.post(rpc + '/claim', json=binding).raise_for_status().json()
                    status, output = 'unavailable', {}
                    if claim['capability'] == key and self.scope() == pinned:
                        try:
                            # A real handler verifies its typed arguments and the pinned UI target again.
                            output = self.handlers[key](claim['arguments'])
                            status = 'completed'
                        except Exception:
                            status, output = 'unknown', {}
                    receipt = dict(binding, permit=claim['permit'], status=status, output=output)
                    self.client.post(rpc + '/result', json=receipt).raise_for_status()
                elif event['type'] == 'message.end':
                    return event['status']
        raise RuntimeError('Interrupted stream. Query the original request ID before any further action.')


def sample_selection(arguments):
    if arguments:
        raise ValueError('No arguments expected.')
    return {'title': 'Example note', 'text': 'The lab recorded 37 successful runs on Tuesday.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', help='Select a specific local hub.')
    parser.add_argument('--hub', type=Path, help='Trusted installed absolute path to CastoriceHub.exe for --auto.')
    parser.add_argument('--auto', action='store_true', help='Discover and remember this hub with Windows DPAPI.')
    parser.add_argument('--forget', action='store_true', help='Forget the local example credential and exit.')
    args = parser.parse_args()
    if args.auto or args.forget:
        if os.name != 'nt':
            parser.error('This example uses Windows DPAPI for automatic reconnection.')
        from host_pairing import ROOTS, connect
        path = Path(os.environ['LOCALAPPDATA']) / 'Castorice Host Example' / 'link.dpapi'
        if args.forget:
            path.unlink(missing_ok=True)
            print('Local example credential removed. Revoke the pairing in Agent settings separately.')
            raise SystemExit
        def display(code, ttl):
            print(f'Compare {code} in Agent settings → 应用接入 within {ttl} seconds. Approve only a matching request.')
        root, bearer = connect('castorice-demo', ['host_document_selection'], path, display,
                               roots=(args.root,) if args.root else ROOTS, wait_seconds=20, executable=args.hub)
    else:
        root = args.root or 'http://127.0.0.1:18573/api/v1/host'
        bearer = getpass.getpass('Pairing key (hidden): ')
    client = HostClient(root, bearer, 'castorice-demo',
                        lambda: ('example-tab', 1), {'document.selection': sample_selection})
    try:
        ticket = client.negotiate('demo', 'sample')
        print('Request ID:', ticket['request_id'])
        if input('Send the sample question to the local Agent? [y/N] ').lower() == 'y':
            state = client.ask(ticket, 'Read the selected text and report the number of successful runs.',
                               lambda e: input(e['arguments_summary'] + '\nApprove once? [y/N] ').lower() == 'y')
            print(state, client.recover(ticket['request_id'])['message']['content'])
    finally:
        client.close()
