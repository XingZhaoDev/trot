"""Picks the provider that the config asks for."""

from __future__ import annotations

import os

import httpx

from trot.providers.base import Provider
from trot.providers.chat import ChatProvider
from trot.providers.responses import ResponsesProvider
from trot.session import Config


def make_provider(config: Config, transport: httpx.BaseTransport | None = None) -> Provider:
    api = config.api
    if api is None:
        api = "responses" if httpx.URL(config.base_url).host == "api.openai.com" else "chat"
    provider = ResponsesProvider if api == "responses" else ChatProvider
    return provider(
        config.base_url,
        os.environ.get(config.api_key_env) if config.api_key_env else None,
        config.model,
        config.max_output_tokens,
        config.extra_body,
        transport,
    )
