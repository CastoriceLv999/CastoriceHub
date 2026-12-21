"""Local ranking for reviewed extension descriptions. Never index prompts, histories or executable schemas."""
from __future__ import annotations

import asyncio
import re
from functools import lru_cache

import httpx
import numpy as np

MODEL = 'qwen3-embedding:0.6b'
SMALL_CATALOG = 24
SHORTLIST = 12
TIMEOUT = 5.0

# The same reviewed descriptions are used by lexical retrieval, embedding and the final classifier.
DESCRIPTIONS = {
    'mcp_displays': '查询本机显示器数量、分辨率、缩放和屏幕布局 | monitors, resolution, scaling',
    'mcp_desktop': '列出当前打开的应用和可见窗口标题，不截屏 | list visible windows',
    'mcp_switch': '切换到已打开的窗口，置于前台 | focus existing window',
    'mcp_browser': '专用可见浏览器搜索、输入、点击、播放视频、暂停和检查播放进度 | visible browser and media',
    'mcp_read': '隔离浏览器渲染 HTTPS 动态页面、读取快照 | render dynamic web page',
    'mcp_click': '进入指定 HTTPS 网页点击链接或按钮并读取结果 | click a web control',
    'mcp_refresh': '重新读取已访问的浏览器页面快照 | refresh browser snapshot',
    'mcp_file_info': '查询单个文件大小、属性、创建和最后修改时间 | file size and timestamps',
    'mcp_file_tail': '读取文本或日志文件末尾几行 | tail log file',
    'mcp_office': '提取 PPTX 演示文稿或幻灯片内容，DOCX、XLSX 转 Markdown | extract slides, Office to Markdown',
    'mcp_git_log': '查询本地 Git 仓库最近提交、历史、作者 | local commit history',
    'mcp_git_branches': '列出本地 Git 仓库分支 | local branches',
    'managed_get_current_time': '查询城市或时区的当前时间 | current local time',
    'managed_convert_time': '给定时间在两个城市或时区之间换算 | convert between time zones',
    'managed_get_time_ago': '某地的几天、几小时或几分钟前具体几点 | time ago',
}


def _tokens(value):
    import jieba
    return [s.casefold() for s in jieba.cut_for_search(value)
            if re.search(r'\w', s) and s not in {'帮', '我', '的', '了', '在', '是', '有', '就', '把', '都', '和', '给', '一下'}]


@lru_cache(maxsize=8)
def _index(docs):
    from rank_bm25 import BM25Okapi
    return BM25Okapi([_tokens(doc) for doc in docs])


def lexical(docs, prompt):
    scores = _index(docs).get_scores(_tokens(prompt))
    return [int(i) for i in np.argsort(-scores, kind='stable') if scores[i] > 0]


def _vectors(data, count):
    vectors = np.asarray(data, dtype=np.float32)
    if (vectors.ndim != 2 or vectors.shape[0] != count or not 1 <= vectors.shape[1] <= 4096
            or not np.isfinite(vectors).all()):
        raise ValueError('Invalid local embeddings')
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    if (norms <= 0).any() or not np.isfinite(norms).all():
        raise ValueError('Invalid local embeddings')
    return vectors / norms


class Ranker:
    """One small cache per application. Only static catalog vectors can survive a turn."""
    def __init__(self):
        self._cache = None

    async def semantic(self, client, base, docs, prompt):
        # A loopback Ollama endpoint can also host cloud-backed models.
        response = await client.post(base + '/api/show', json={'model': MODEL})
        info = response.raise_for_status().json()
        if (not isinstance(info, dict) or info.get('remote_host') or info.get('remote_model')
                or not info.get('model_info') or 'embedding' not in (info.get('capabilities') or ())):
            raise ValueError('Local embedding model unavailable')
        key = (base, info.get('modified_at'), docs)
        cache = self._cache
        cached = cache is not None and cache[0] == key
        inputs = [prompt] if cached else [*docs, prompt]
        response = await client.post(base + '/api/embed', json={
            'model': MODEL, 'input': inputs, 'options': {'num_ctx': 1024}, 'truncate': True,
        })
        vectors = _vectors(response.raise_for_status().json()['embeddings'], len(inputs))
        index = cache[1] if cached else vectors[:-1]
        self._cache = (key, index.copy()) if not cached else cache
        return [int(i) for i in np.argsort(-(index @ vectors[-1]), kind='stable')]

    async def rank(self, client, base, items, prompt):
        if not items:
            return (), 'none'
        docs = tuple(i.name + ' ' + DESCRIPTIONS.get(i.name, i.title) for i in items)
        matches, method = [], 'catalog'
        try:
            async with asyncio.timeout(TIMEOUT):
                matches = await asyncio.to_thread(lexical, docs, prompt)
                method = 'bm25'
                semantic = await self.semantic(client, base, docs, prompt)
                # Reciprocal rank fusion. A keyword miss cannot remove a semantic match.
                scores = [0.0] * len(items)
                for ranking in (matches[:4], semantic):
                    for position, index in enumerate(ranking):
                        scores[index] += 1 / (10 + position)
                matches = sorted(range(len(items)), key=lambda i: -scores[i])
                method = 'hybrid'
        except (ValueError, TypeError, KeyError, ImportError, TimeoutError, OSError, httpx.HTTPError, RecursionError):
            pass
        indices = list(dict.fromkeys([*matches, *range(len(items))]))
        if len(indices) > SMALL_CATALOG:
            indices = indices[:SHORTLIST]
        return tuple(items[i] for i in indices), method
