"""What providers share: one streaming POST, server-sent events, and errors."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from trot.providers.base import ErrorKind, ProviderError, Reply

# Servers send keep-alive comments while a model thinks, so a long silence means trouble.
TIMEOUT = httpx.Timeout(connect=15, read=300, write=60, pool=15)
CONTEXT_FULL = re.compile(
    r"context[ _](length|window|size)|maximum context|prompt is too long", re.IGNORECASE
)
# OpenAI answers 429 to these as well, but waiting does not bring the money back.
OUT_OF_MONEY = re.compile(
    r"insufficient_quota|credit_balance_exhausted|(spend|usage)_limit_exceeded"
)
MAX_ERROR_TEXT = 600


def make_client(api_key: str | None, transport: httpx.BaseTransport | None) -> httpx.Client:
    headers = {"Authorization": f"Bearer {api_key.strip()}"} if api_key else {}
    return httpx.Client(headers=headers, timeout=TIMEOUT, transport=transport)


def post_stream(
    client: httpx.Client,
    url: str,
    body: dict[str, Any],
    read: Callable[[Iterator[dict[str, Any] | None]], Reply],
) -> Reply:
    """Send the request and let read turn the events into a reply."""
    try:
        with client.stream("POST", url, json=body) as response:
            if response.status_code != 200:
                response.read()
                raise http_error(response)
            if "application/json" in response.headers.get("content-type", ""):
                response.read()
                raise unstreamed_error(response)
            return read(json_events(response.iter_bytes()))
    except (httpx.UnsupportedProtocol, httpx.LocalProtocolError, httpx.InvalidURL) as error:
        raise ProviderError("fatal", f"cannot send a request to {url}: {error}") from error
    except httpx.HTTPError as error:
        detail = str(error) or type(error).__name__
        raise ProviderError("retry", f"network error: {detail}") from error


def json_events(chunks: Iterable[bytes]) -> Iterator[dict[str, Any] | None]:
    """Each event as an object; None for the [DONE] that ends some streams."""
    for data in sse_data(chunks):
        if data.strip() == "[DONE]":
            yield None
            return
        try:
            event = json.loads(data)
        except ValueError as error:
            raise ProviderError("retry", "the API sent an unreadable event") from error
        if isinstance(event, dict):
            yield event


def sse_data(chunks: Iterable[bytes]) -> Iterator[str]:
    """The data of each server-sent event. Comments and other fields are skipped.

    Lines are split by hand: httpx's iter_lines also splits at characters such as U+2028,
    which may appear unescaped inside JSON strings.
    """
    buffer = b""
    data: list[str] = []
    for chunk in chunks:
        buffer += chunk
        *lines, buffer = buffer.split(b"\n")
        for raw in lines:
            line = raw.rstrip(b"\r").decode("utf-8", "replace")
            if line.startswith("data:"):
                data.append(line[5:].removeprefix(" "))
            elif not line and data:
                yield "\n".join(data)
                data = []
    last = buffer.rstrip(b"\r").decode("utf-8", "replace")
    if last.startswith("data:"):
        data.append(last[5:].removeprefix(" "))
    if data:
        yield "\n".join(data)


# --- errors ---------------------------------------------------------------------------


def http_error(response: httpx.Response) -> ProviderError:
    try:
        body = response.json()
    except ValueError:
        body = {"error": {"message": response.text.strip() or response.reason_phrase}}
    return error_from_body(body, response.status_code, retry_after(response))


def unstreamed_error(response: httpx.Response) -> ProviderError:
    """A 200 answer can still hold an error instead of a stream."""
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict) and body.get("error"):
        return error_from_body(body, None)
    return ProviderError("fatal", "the API did not stream its reply")


def error_from_body(body: Any, status: int | None, wait: float | None = None) -> ProviderError:
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        error = {"message": str(error or body)}
    metadata = error.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    code = error.get("code")
    if status is None and str(code).isdigit():
        status = int(code)
    refused = status in (400, 422) or (
        status is None and "invalid" in f"{code} {error.get('type')}"
    )

    message = str(error.get("message") or "no message")
    if metadata.get("raw"):  # what the provider behind OpenRouter said
        message += f" ({metadata['raw']})"
    marks = f"{code} {metadata.get('error_type')} {message}"
    kind: ErrorKind
    if OUT_OF_MONEY.search(f"{code} {error.get('type')}"):
        kind = "fatal"
    elif status == 413 or (status in (None, 400, 422) and CONTEXT_FULL.search(marks)):
        kind = "context_full"
    elif refused:
        kind = "rejected"
    elif status is None or status in (408, 409, 429) or status >= 500:
        kind = "retry"
    elif status == 402 and wait is not None:  # only the budget for requests in flight is used up
        kind = "retry"
    else:
        kind = "fatal"
    if len(message) > MAX_ERROR_TEXT:
        message = message[:MAX_ERROR_TEXT] + "…"
    return ProviderError(kind, f"HTTP {status}: {message}" if status else message, wait)


def retry_after(response: httpx.Response) -> float | None:
    """The Retry-After header in seconds; it holds a number or a date."""
    value = response.headers.get("retry-after")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        date = parsedate_to_datetime(value)
    except ValueError:
        return None
    if date.tzinfo is None:
        date = date.replace(tzinfo=UTC)
    return max(0.0, date.timestamp() - time.time())
