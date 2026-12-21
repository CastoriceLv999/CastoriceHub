"""Prices for cost estimates and the cost caps. All prices are in CNY.

Sources, checked 2026-12-16:
- Models: Alibaba Cloud Model Studio list prices for the China (Beijing) region, per million
  tokens. Thinking output costs the same as other output. Cached input is counted at the full
  input price, because the cache discount for these models is shown only in the console; costs
  therefore err high.
- DashScope built-in tools, per request: web_search 4 CNY and web_search_image 24 CNY per 1,000
  requests, image_search 48 CNY per 1,000. web_extractor and code_interpreter are free for a
  limited time; the text they add is still billed as model input.
- Web search of the generation API (`enable_search`, used by the chat page), per search: 3 CNY per
  1,000 with the default "turbo" strategy, 4 CNY per 1,000 with "max".
- Embeddings (document search): text-embedding-v3 and text-embedding-v4, 0.5 CNY per million tokens.
- Image and video generation are estimates. No Beijing list price was found for qwen-image-3.0
  or wan3.0-video-prime. The image price is set above the 0.18 CNY per image that a third party
  reported for qwen-image-3.0. The video prices are wan3.0's Singapore list prices (0.05, 0.10
  and 0.20 USD per second at 480P, 720P and 1080P) at 7.2 CNY per USD; Beijing prices are
  usually lower.

`price_for()` returns None for a model that is not listed; the turn's cost then shows as unknown
and the caps count only the tools whose price is known. The same goes for the costs outside agent
turns (`chat_cost()`, `embedding_cost()`), which the daily cap counts too.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

CURRENCY = 'CNY'
LONG_CONTEXT = 256 * 1024
"""Requests with more input tokens than this use a model's long-context prices."""


@dataclass(frozen=True)
class PriceTier:
    """Prices for a request whose input is longer than `above_input_tokens`."""

    above_input_tokens: int
    input: Decimal
    output: Decimal


@dataclass(frozen=True)
class ModelPrice:
    """A model's prices: per million tokens, and per request for each DashScope built-in tool."""

    input: Decimal
    output: Decimal
    cached_input: Decimal | None = None
    tool_request: Mapping[str, Decimal] = field(default_factory=dict)
    """By DashScope tool name, such as 'web_search'."""
    currency: str = CURRENCY
    tiers: tuple[PriceTier, ...] = ()
    """Long-context prices. DashScope picks the tier for each request by its input length."""

    def cost(self, usage: Any) -> Decimal:
        """The cost of one model request; `usage` is a Pydantic AI `RequestUsage`."""
        requests = sum((self.tool_request.get(key.removesuffix('_requests'), Decimal(0)) * count
                        for key, count in usage.details.items() if key.endswith('_requests')), Decimal(0))
        return self.token_cost(usage.input_tokens, usage.output_tokens, usage.cache_read_tokens) + requests

    def token_cost(self, input_tokens: int, output_tokens: int, cache_read_tokens: int = 0) -> Decimal:
        """The cost of one request's tokens."""
        input_price, output_price = self.input, self.output
        for tier in sorted(self.tiers, key=lambda tier: tier.above_input_tokens):
            if input_tokens > tier.above_input_tokens:
                input_price, output_price = tier.input, tier.output
        cached = cache_read_tokens if self.cached_input is not None else 0
        return ((input_tokens - cached) * input_price + cached * (self.cached_input or Decimal(0))
                + output_tokens * output_price) / Decimal(1_000_000)


TOOL_REQUEST_PRICES: Mapping[str, Decimal] = {
    'web_search': Decimal('0.004'),
    'web_extractor': Decimal('0'),
    'code_interpreter': Decimal('0'),
    'web_search_image': Decimal('0.024'),
    'image_search': Decimal('0.048'),
}


def _model(input_price: str, output_price: str, long_context: tuple[str, str] | None = None) -> ModelPrice:
    tiers = (PriceTier(LONG_CONTEXT, Decimal(long_context[0]), Decimal(long_context[1])),) if long_context else ()
    return ModelPrice(Decimal(input_price), Decimal(output_price), tool_request=TOOL_REQUEST_PRICES, tiers=tiers)


MODEL_PRICES: Mapping[str, ModelPrice] = {
    'qwen4-max': _model('10', '30'),
    'qwen4-35b-a3b': _model('0.4', '2.4'),
    'qwen3.8-max': _model('12', '36'),
    'qwen3.8-flash': _model('0.8', '2.7'),
    'qwen3.7-max': _model('12', '36'),
    'qwen3.7-plus': _model('2', '8', ('6', '24')),
    'qwen3.6-plus': _model('2', '12', ('8', '48')),
    'qwen3.6-flash': _model('1.2', '7.2', ('4.8', '28.8')),
}

SEARCH_PRICES: Mapping[str, Decimal] = {'turbo': Decimal('0.003'), 'max': Decimal('0.004')}
"""Per web search of the generation API (`enable_search`), by search strategy; "turbo" is the default."""

EMBEDDING_PRICES: Mapping[str, Decimal] = {'text-embedding-v3': Decimal('0.5'), 'text-embedding-v4': Decimal('0.5')}
"""Per million input tokens."""

IMAGE_PRICES: Mapping[str, Decimal] = {'qwen-image-3.0': Decimal('0.25')}
"""Per generated image (estimate)."""

VIDEO_PRICES: Mapping[str, Mapping[str, Decimal]] = {
    'wan3.0-video-prime': {'480P': Decimal('0.36'), '720P': Decimal('0.72'), '1080P': Decimal('1.44')},
}
"""Per second of generated video, by resolution (estimate)."""

LONGEST_VIDEO_SECONDS = 30
"""A video of automatic length (duration -1) is estimated at the longest a video can be."""

_SNAPSHOT = re.compile(r'-(latest|\d{4}-\d{2}-\d{2})$')


def _lookup(table: Mapping[str, Any], model: str | None) -> Any:
    name = (model or '').strip().lower()
    return table.get(name) or table.get(_SNAPSHOT.sub('', name))


def price_for(model: str | None) -> ModelPrice | None:
    """A model's prices; dated snapshots such as 'qwen4-35b-a3b-2026-11-01' use the base model's."""
    return _lookup(MODEL_PRICES, model)


def image_price(model: str | None) -> Decimal | None:
    return _lookup(IMAGE_PRICES, model)


def video_price(model: str | None, resolution: str) -> Decimal | None:
    prices = _lookup(VIDEO_PRICES, model)
    return prices.get(resolution) if prices else None


def search_cost(searches: int, strategy: str | None = None) -> Decimal:
    """What `searches` web searches of the generation API cost; an unknown strategy counts as the dearest."""
    price = SEARCH_PRICES.get((strategy or 'turbo').lower(), max(SEARCH_PRICES.values()))
    return price * max(searches, 0)


def chat_cost(model: str | None, input_tokens: int, output_tokens: int, searches: int = 0,
              strategy: str | None = None) -> Decimal | None:
    """One chat-page message on DashScope's generation API: its tokens and web searches. None when
    neither is known to cost anything, because the model is not listed and it did not search."""
    price = price_for(model)
    search = search_cost(searches, strategy)
    if price is None:
        return search or None
    return price.token_cost(input_tokens, output_tokens) + search


def embedding_cost(model: str | None, tokens: int) -> Decimal | None:
    """What one embedding request cost; None for a model that is not listed."""
    price = _lookup(EMBEDDING_PRICES, model)
    return price * max(tokens, 0) / Decimal(1_000_000) if price is not None else None


def video_estimate(model: str | None, resolution: str, seconds: int) -> Decimal | None:
    """What a video is estimated to cost; `seconds` -1 (automatic length) counts as the longest."""
    price = video_price(model, resolution)
    if price is None:
        return None
    return price * (seconds if seconds > 0 else LONGEST_VIDEO_SECONDS)


def money(amount: Decimal) -> str:
    """An amount as the user sees it: 0.25, 3.60, 10.00."""
    return f'{amount:.2f}'
