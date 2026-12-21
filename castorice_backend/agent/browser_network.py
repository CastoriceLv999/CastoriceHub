"""Local CONNECT transport for the visible browser. No decryption or browsing logs."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import ipaddress
import re
import socket

import httpx

from .mcp_bridge import BridgeError, public_url
from .public_web import _https_proxy


async def public_ipv4(host):
    records = await asyncio.get_running_loop().getaddrinfo(host, 443, family=socket.AF_INET, type=socket.SOCK_STREAM)
    addresses = [ipaddress.ip_address(r[4][0]) for r in records]
    proxy = await asyncio.to_thread(_https_proxy, public_url("https://" + host), addresses)
    if proxy:
        return httpx.URL(proxy)
    if not addresses or any(not a.is_global or a.is_multicast or a.is_reserved for a in addresses):
        raise BridgeError('url')
    return str(addresses[0])


async def _copy(reader, writer):
    while buf := await reader.read(65536):
        writer.write(buf)
        await writer.drain()


async def _relay(reader, writer):
    remote = None
    jobs = []
    try:
        async with asyncio.timeout(12):
            header = await reader.readuntil(b'\r\n\r\n')
            m = re.fullmatch(rb'CONNECT ([a-zA-Z0-9.-]{1,253}):443 HTTP/1\.[01]', header.split(b'\r\n', 1)[0])
            if not m:
                return
            host = public_url('https://' + m[1].decode('ascii')).host
            ip = await public_ipv4(host)
            if isinstance(ip, httpx.URL):
                upstream, remote = await asyncio.open_connection(ip.host, ip.port)
                remote.write(f'CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n'.encode("ascii"))
                await remote.drain()
                response = await upstream.readuntil(b'\r\n\r\n')
                if not re.match(rb'HTTP/1\.[01] 200 ', response):
                    return
            else:
                upstream, remote = await asyncio.open_connection(ip, 443, family=socket.AF_INET)
            writer.write(b'HTTP/1.1 200 Connection Established\r\n\r\n')
            await writer.drain()
        jobs = [asyncio.create_task(_copy(reader, remote)), asyncio.create_task(_copy(upstream, writer))]
        await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
    except (TimeoutError, OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, BridgeError):
        pass
    finally:
        writer.close()
        if remote:
            remote.close()
        for t in jobs:
            t.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)


@asynccontextmanager
async def public_proxy():
    connections = set()
    def accept(reader, writer):
        if len(connections) >= 192:
            writer.close()
            return
        task = asyncio.create_task(_relay(reader, writer))
        connections.add(task)
        task.add_done_callback(connections.discard)

    server = await asyncio.start_server(accept, '127.0.0.1', 0, limit=8192)
    try:
        yield 'http://127.0.0.1:' + str(server.sockets[0].getsockname()[1])
    finally:
        server.close()
        for task in connections:
            task.cancel()
        await asyncio.gather(*connections, return_exceptions=True)
        # A reset TCP connection on the Windows Proactor loop can delay transport cleanup.
        try:
            await asyncio.wait_for(server.wait_closed(), 2)
        except TimeoutError:
            pass
