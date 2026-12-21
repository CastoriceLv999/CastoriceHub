"""Pydantic AI model for a model served by Ollama on this computer, over Ollama's OpenAI Responses API.

Ollama serves `/v1/responses` in the same wire format as DashScope for text, images, reasoning
and function tools, so this reuses `DashScopeResponsesModel` with these differences (checked
against Ollama 0.40.22 on 2026-12-16):

- No built-in tools. Web search, page reading and code run on DashScope's servers, inside a
  DashScope response; a local model cannot call them.
- Thinking is switched off with `reasoning: {"effort": "none"}`. Ollama ignores DashScope's
  `enable_thinking`. Nothing is sent to a model that cannot think.
- No API key, and requests go straight to the local server, never through a system proxy.

The context window is set in Ollama itself (the Ollama app's "Context length", or the
OLLAMA_CONTEXT_LENGTH variable); the Responses API ignores a per-request size. A request that
does not fit fails with HTTP 400 "request (N tokens) exceeds the available context size
(M tokens)"; the engine turns that into a message about the setting.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.native_tools import AbstractNativeTool
from pydantic_ai.profiles import ModelProfile
from pydantic_ai.settings import ModelSettings

from .dashscope_responses import DashScopeResponsesModel, DashScopeResponsesSettings

__all__ = ('DEFAULT_OLLAMA_URL', 'OllamaResponsesModel')

DEFAULT_OLLAMA_URL = 'http://127.0.0.1:11434'


class OllamaResponsesModel(DashScopeResponsesModel):
    """A model on a local Ollama server. `base_url` is the server's root, as in the settings."""

    service_name = 'Ollama'

    def __init__(
        self,
        model_name: str,
        *,
        base_url: str = DEFAULT_OLLAMA_URL,
        can_think: bool = True,
        http_client: httpx.AsyncClient | None = None,
        settings: ModelSettings | None = None,
        profile: ModelProfile | None = None,
    ) -> None:
        """`can_think`: whether the model supports thinking, as Ollama's /api/show reports it."""
        super().__init__(
            model_name,
            api_key='ollama',  # Ollama ignores the key; the base class requires one.
            base_url=base_url.rstrip('/') + '/v1',
            http_client=http_client,
            settings=settings,
            profile={'supported_native_tools': frozenset(), **(profile or {})},
        )
        self._can_think = can_think

    @property
    def system(self) -> str:
        return 'ollama'

    @classmethod
    def supported_native_tools(cls) -> frozenset[type[AbstractNativeTool]]:
        return frozenset()

    @asynccontextmanager
    async def _client(self) -> AsyncIterator[httpx.AsyncClient]:
        if self._http_client is not None:
            yield self._http_client
            return
        async with httpx.AsyncClient(trust_env=False) as client:
            yield client

    def _build_body(
        self,
        messages: list[ModelMessage],
        settings: DashScopeResponsesSettings,
        params: ModelRequestParameters,
        *,
        stream: bool,
    ) -> dict[str, Any]:
        body = super()._build_body(messages, settings, params, stream=stream)
        thinking = body.pop('enable_thinking', None)
        if thinking is False and self._can_think and 'reasoning' not in body:
            body['reasoning'] = {'effort': 'none'}
        return body
