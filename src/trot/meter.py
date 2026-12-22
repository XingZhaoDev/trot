"""What a session has used so far, and the one line about it that the model sees."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Any

from trot.providers.base import Message, Usage
from trot.session import Config, Prices


def estimate_tokens(value: Any) -> int:
    """A rough count that needs no tokenizer: 4 ASCII characters, or 1 other, per token."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    ascii_count = sum(map(str.isascii, text))
    return ascii_count // 4 + len(text) - ascii_count


def estimate_messages(messages: list[Message]) -> int:
    return sum(map(estimate_tokens, messages))


def cost_of(usage: Usage, prices: Prices) -> float:
    cached_price = prices.input if prices.cached_input is None else prices.cached_input
    write_price = prices.input if prices.cache_write is None else prices.cache_write
    plain = max(0, usage.input_tokens - usage.cached_tokens - usage.cache_write_tokens)
    return (
        plain * prices.input
        + usage.cached_tokens * cached_price
        + usage.cache_write_tokens * write_price
        + usage.output_tokens * prices.output
    ) / 1_000_000


def short(count: int) -> str:
    """310_000 → 310k"""
    if count < 1000:
        return str(count)
    if count < 9_950:
        return f"{count / 1000:.1f}k"
    if count < 999_500:
        return f"{count / 1000:.0f}k"
    return f"{count / 1_000_000:.1f}M"


@dataclass
class Meter:
    """Totals for a whole session, across restarts."""

    turns: int = 0
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    seconds: float = 0.0
    """Time spent working, without the time spent waiting for the user."""
    context_tokens: int = 0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Meter:
        return cls(**data)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def record(self, usage: Usage, config: Config) -> None:
        self.input_tokens += usage.input_tokens
        self.cached_tokens += usage.cached_tokens
        self.output_tokens += usage.output_tokens
        if config.prices:
            self.cost_usd += cost_of(usage, config.prices)

    def limit_reached(self, config: Config) -> str | None:
        """Which setting says to stop now, if any."""
        if config.max_turns is not None and self.turns >= config.max_turns:
            return "max_turns"
        if config.max_cost_usd is not None and self.cost_usd >= config.max_cost_usd:
            return "max_cost"
        return None

    def line(self, config: Config) -> str:
        context = f"context {self.context_tokens:,}"
        if config.context_window:
            context += f" / {config.context_window:,}"
        parts = [
            f"turn {self.turns}",
            f"{context} tokens",
            f"in {short(self.input_tokens)} (cached {short(self.cached_tokens)})",
            f"out {short(self.output_tokens)}",
        ]
        if config.prices:
            cost = f"${self.cost_usd:.2f}"
            if config.max_cost_usd is not None:
                cost += f" of ${config.max_cost_usd:.2f}"
            parts.append(cost)
        parts.append(f"{self.seconds / 60:.1f} min")
        return " · ".join(parts)
