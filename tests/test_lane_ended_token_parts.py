"""AA-lane-ended-token-parts: claude's result line carries token PARTS (input_tokens, output_tokens,
cache reads and writes, each separate and additive) but no total, so the packaged claude rules set
no `tokens` field and lane.ended reported tokens null for every claude lane. usage_of now sums the
parts when a usage event has no `tokens`; a stream with none still reports null (never 0)."""

from __future__ import annotations

from pathlib import Path

from ddflow.config import Config
from ddflow.services.engines import stream_map as SM
from ddflow.services.lanes import ended as EN
from ddflow.services.lanes import prepare as PR

HAND = Path(__file__).parent / "fixtures" / "streams" / "claude" / "ok-tool-turn.jsonl"
CLAUDE_OK = (
    Path(__file__).parent
    / "fixtures"
    / "streams"
    / "claude"
    / "probes"
    / "p02-reply-ok-verbose.jsonl"
)


def _ev(event: str, **fields):
    return SM.Event(event, fields)


def test_token_parts_are_summed_when_there_is_no_total():
    use = EN.usage_of([_ev("usage", cost=0.1, input_tokens=300, output_tokens=38)])
    assert use.tokens == {"total": 338} and use.cost_usd == 0.1


def test_a_total_wins_over_parts_and_events_add_up():
    use = EN.usage_of([
        _ev("usage", tokens=1000, input_tokens=1, output_tokens=1),
        _ev("usage", input_tokens=5, output_tokens=7),
    ])  # fmt: skip
    assert use.tokens == {"total": 1012}


def test_one_part_alone_counts_and_none_stays_unavailable():
    assert EN.usage_of([_ev("usage", output_tokens=9)]).tokens == {"total": 9}
    assert EN.usage_of([_ev("usage", cost=0.2)]).tokens is None
    assert EN.usage_of([]).tokens is None


def test_bad_part_values_are_not_counted():
    use = EN.usage_of(
        [_ev("usage", input_tokens=True, output_tokens=-4), _ev("usage", input_tokens="7")]
    )
    assert use.tokens is None


def test_a_recorded_claude_run_reports_its_tokens_at_lane_end(tmp_path):
    rules, _ = PR.stream_rules("claude", tmp_path, Config())
    evs = list(SM.map_stream(CLAUDE_OK.read_text().splitlines(), rules))
    use = EN.usage_of(evs)
    usage = next(e for e in evs if e.event == "usage")
    parts = ("input_tokens", "output_tokens", "cache_read", "cache_write")
    assert use.tokens == {"total": sum(usage.fields.get(k, 0) for k in parts)}
    assert use.tokens["total"] > 0


def test_cache_parts_count_because_input_tokens_excludes_them(tmp_path):
    """ok-tool-turn: input 300, output 38, cache read 1200, cache write 0 -> 1538 processed."""
    rules, _ = PR.stream_rules("claude", tmp_path, Config())
    evs = list(SM.map_stream(HAND.read_text().splitlines(), rules))
    assert EN.usage_of(evs).tokens == {"total": 1538}
