import pytest

from trot.meter import Meter, cost_of, estimate_tokens, short
from trot.providers.base import Usage
from trot.session import Config, Prices


def test_line_matches_the_design():
    meter = Meter(
        turns=12,
        context_tokens=48_210,
        input_tokens=310_000,
        cached_tokens=220_000,
        output_tokens=18_000,
        cost_usd=0.84,
        seconds=372,
    )
    config = Config(context_window=200_000, max_cost_usd=5, prices=Prices(3, 15))
    assert meter.line(config) == (
        "turn 12 · context 48,210 / 200,000 tokens · in 310k (cached 220k) · out 18k"
        " · $0.84 of $5.00 · 6.2 min"
    )


def test_unknown_values_are_left_out():
    assert Meter(turns=1).line(Config()) == (
        "turn 1 · context 0 tokens · in 0 (cached 0) · out 0 · 0.0 min"
    )
    assert " · $0.00 · " in Meter().line(Config(prices=Prices(1, 1)))


def test_cost():
    usage = Usage(1_000_000, 100_000, cached_tokens=600_000, cache_write_tokens=100_000)
    assert cost_of(usage, Prices(3, 15)) == pytest.approx(3 + 1.5)
    prices = Prices(3, 15, cached_input=0.3, cache_write=3.75)
    assert cost_of(usage, prices) == pytest.approx(0.9 + 0.18 + 0.375 + 1.5)


@pytest.mark.parametrize(
    ("count", "text"),
    [(0, "0"), (999, "999"), (1000, "1.0k"), (9_949, "9.9k"), (9_950, "10k"),
     (310_499, "310k"), (999_499, "999k"), (999_500, "1.0M"), (2_340_000, "2.3M")],
)  # fmt: skip
def test_short(count, text):
    assert short(count) == text


def test_estimate():
    assert estimate_tokens("a" * 400) == 100
    assert estimate_tokens("上下文") == 3


def test_round_trip():
    meter = Meter(turns=3, cost_usd=0.5)
    assert Meter.from_dict(meter.to_dict()) == meter
