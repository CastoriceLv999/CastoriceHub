"""Public web tools for local inference. No provider keys, user cookies or paid fallback."""
from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from html.parser import HTMLParser
from urllib.request import getproxies, proxy_bypass
from xml.etree import ElementTree

import httpx

from .text import text
from .tools import Rendered, Source, ToolError, ToolSpec
from .web_search import MAX_PAGE_TEXT, MAX_SOURCES, ReadWebPages, SearchWeb

_HEADERS = {'User-Agent': 'Mozilla/5.0 Castorice/1.0', 'Accept-Encoding': 'identity'}
_LIMIT = 2_000_000


async def _download(url, *, headers=None, extensions=None, transport=None, proxy=None):
    async with httpx.AsyncClient(timeout=8, trust_env=False, transport=transport, headers=_HEADERS, proxy=proxy) as client:
        async with client.stream('GET', url, headers=headers, extensions=extensions) as response:
            response.raise_for_status()
            if response.headers.get('content-encoding', 'identity') != 'identity':
                raise ValueError
            data = bytearray()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > _LIMIT:
                    raise ValueError
                data.extend(chunk)
            return bytes(data), response.headers.get('content-type', '').split(';')[0].lower()


async def search_public(query, transport=None):
    url = httpx.URL('https://www.bing.com/search', params={'format': 'rss', 'q': query})
    data, _ = await _download(url, transport=transport)
    if b'<!DOCTYPE' in data.upper():
        raise ValueError
    items = []
    for node in ElementTree.fromstring(data).findall('./channel/item'):
        link = node.findtext('link', '').strip()
        title = node.findtext('title', '').strip()
        if (not title or len(link) > 1200 or not link.startswith(('https://', 'http://'))
                or not httpx.URL(link).host or httpx.URL(link).userinfo):
            continue
        items.append({'title': title[:220], 'url': link, 'snippet': node.findtext('description', '')[:500]})
        if len(items) == MAX_SOURCES:
            break
    return items


class _Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts, self.title = [], []
        self.hidden = self.in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style', 'noscript', 'template'):
            self.hidden = True
        if tag == 'title':
            self.in_title = True

    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'noscript', 'template'):
            self.hidden = False
        if tag == 'title':
            self.in_title = False

    def handle_data(self, data):
        if not self.hidden:
            (self.title if self.in_title else self.parts).append(data)


def _https_proxy(url, ips):
    """Some Windows proxies synthesize benchmark addresses. Never connect to those IPs.
    Send only approved HTTPS domain names to the configured local CONNECT proxy."""
    host = url.raw_host.decode('ascii').lower()
    if (url.scheme != 'https' or not ips or not all(ip in ipaddress.ip_network('198.18.0.0/15') for ip in ips)
            or not re.fullmatch(r'(?:[a-z0-9-]{1,63}\.)+[a-z]{2,63}', host)
            or host.endswith(('.localhost', '.local', '.lan', '.internal', '.home', '.arpa', '.onion'))
            or proxy_bypass(host)):
        return None
    proxy = httpx.URL(getproxies().get('https', ''))
    if proxy.scheme == 'http' and proxy.host in ('127.0.0.1', '::1') and proxy.port and not proxy.userinfo:
        return str(proxy)
    return None


async def read_public(raw, transport=None):
    # Resolve once, reject mixed/private answers, then pin the TCP destination. Retain
    # the original hostname for TLS and Host. Redirects require a new approved URL.
    url = httpx.URL(raw)
    if (url.scheme not in ('http', 'https') or not url.host or url.userinfo or url.port is not None
            or len(raw) > 1500 or '%' in url.host or '\\' in raw):
        raise ValueError
    answers = await asyncio.get_running_loop().getaddrinfo(
        url.host, 443 if url.scheme == 'https' else 80, type=socket.SOCK_STREAM)
    ips = [ipaddress.ip_address(a[4][0]) for a in answers]
    proxy = await asyncio.to_thread(_https_proxy, url, ips)
    if proxy:
        data, mime = await _download(url, proxy=proxy, transport=transport)
    else:
        if not ips or any(not ip.is_global or ip.is_multicast or getattr(ip, 'ipv4_mapped', None) for ip in ips):
            raise ValueError
        ip = min(ips, key=lambda addr: addr.version)
        data, mime = await _download(url.copy_with(host=str(ip)), headers={'Host': url.netloc.decode('ascii')},
                                     extensions={'sni_hostname': url.raw_host.decode('ascii')}, transport=transport)
    if mime not in ('text/html', 'text/plain', 'application/xhtml+xml'):
        raise ValueError
    html = data.decode('utf-8', errors='replace')
    page = _Page()
    if mime == 'text/plain':
        page.parts.append(html)
    else:
        page.feed(html)
        page.close()
    body = ' '.join(' '.join(page.parts).split())
    if not body:
        raise ValueError
    return {'url': str(url), 'title': ' '.join(page.title).strip()[:220] or url.host,
            'text': body[:MAX_PAGE_TEXT], 'truncated': len(body) > MAX_PAGE_TEXT}


def public_tools():
    async def search(context, args):
        try:
            items = await search_public(args.query)
        except (ValueError, httpx.HTTPError, httpx.InvalidURL, ElementTree.ParseError, LookupError):
            raise ToolError(text(context.lang, 'public.failed')) from None
        for item in items:
            item['cite'] = context.cite(Source('web', title=item['title'], url=item['url']))
        return {'sources': items}

    async def extract(context, args):
        pages, unavailable = [], []
        for url in args.urls:
            try:
                page = await read_public(url)
            except (ValueError, OSError, httpx.HTTPError, httpx.InvalidURL):
                unavailable.append(url)
                continue
            page['cite'] = context.cite(Source('web', title=page['title'], url=page['url']))
            pages.append(page)
        if not pages:
            raise ToolError(text(context.lang, 'public.read_failed'))
        return {'pages': pages, 'unavailable': unavailable}

    def render(data, args, lang):
        return Rendered(text(lang, 'public.results', count=len(data.get('sources', data.get('pages', [])))), output=data)

    return (
        ToolSpec('web_search', {'zh-CN': '正在搜索公开网页', 'en-US': 'Searching the public web'},
                 {'zh-CN': '公开网页搜索', 'en-US': 'Public web search'}, parameters=SearchWeb,
                 description='Search Bing public web results. Use a short query, excluding personal data.',
                 handler=search, render=render, cites=True, approval='always', timeout=15,
                 approval_preview=lambda args, lang: text(lang, 'public.ask', query=args.query),
                 instructions=lambda lang: text(lang, 'public.note')),
        ToolSpec('web_extract', {'zh-CN': '正在读取公开网页', 'en-US': 'Reading public pages'},
                 {'zh-CN': '公开网页读取', 'en-US': 'Read public pages'}, parameters=ReadWebPages,
                 description='Read public HTTP(S) articles from exact URLs. No login, redirects or script execution.',
                 handler=extract, render=render, cites=True, approval='always', timeout=32,
                 approval_preview=lambda args, lang: text(lang, 'public.pages', urls='\n'.join(args.urls)),
                 instructions=lambda lang: text(lang, 'public.note')),
    )
