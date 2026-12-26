"""The parity corpus shared with the TypeScript engine port.

See tests/corpus.py for what the corpus is and how to regenerate it.
"""
from __future__ import annotations

import json
from collections import Counter

import pytest

from tests.corpus import (
    CORPUS_PATH,
    PRESETS_PATH,
    build_corpus,
    dumps,
    presets_json,
    run_case,
)


@pytest.fixture(scope="module")
def checked_in() -> list[dict]:
    return json.loads(CORPUS_PATH.read_text(encoding="utf-8"))


def test_checked_in_corpus_is_current():
    """If this fails the engine's behaviour changed: regenerate with
    `python -m tests.corpus --write`, then update workers/engine/ to match."""
    assert CORPUS_PATH.read_text(encoding="utf-8") == dumps(build_corpus())
    assert PRESETS_PATH.read_text(encoding="utf-8") == presets_json()


def test_every_case_reproduces_from_its_json_input(checked_in):
    # Same path the TypeScript tests take: decode the JSON, run, compare.
    for case in checked_in:
        assert run_case(case) == case["expected"], case["name"]


def test_corpus_exercises_every_outcome(checked_in):
    decisions = [c["expected"] for c in checked_in if c["kind"] == "decide"]
    causes = Counter((d["action"], d["cause"]) for d in decisions)
    expected = {
        ("open", "cooling"),
        ("close", "comfort_floor"), ("close", "air_quality"), ("close", "humidity"),
        ("close", "wind"), ("close", "too_cold"), ("close", "warmup"),
        ("close", "rain"), ("close", "gusts"),
        ("wait_until", "no_forecast"), ("wait_until", "not_yet"),
        ("wait_until", "no_windows"), ("wait_until", "windows_blocked"),
        ("wait_until", "not_useful"),
    }
    assert expected <= set(causes), f"missing: {expected - set(causes)}"

    advances = [c["expected"] for c in checked_in if c["kind"] == "advance"]
    assert any(a["notify"] for a in advances) and any(not a["notify"] for a in advances)
    assert any(a["state"]["away_since"] for a in advances)
    assert any(a["state"]["opens_at"] for a in advances)
    assert any(a["state"]["last_close_cause"] for a in advances)
    # An OPEN that only adds to what is open names just the new windows.
    assert any(
        a["notify"] and a["state"]["last_action"] == "open"
        and 0 < len(a["news"]) < len(a["state"]["open_windows"])
        for a in advances
    )
    estimates = [c["expected"] for c in checked_in if c["kind"] == "indoor"]
    assert any(e["is_estimate"] for e in estimates) and any(not e["is_estimate"] for e in estimates)
    assert {c["kind"] for c in checked_in} == {
        "decide", "advance", "timeline", "format", "indoor",
    }
