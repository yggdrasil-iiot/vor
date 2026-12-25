"""Muninn's Q-wire v2 (docs/contracts/upstream/q-wire-v2.md) on Vor's side: sample numbers, replayed
samples (W22, W24) and the late Will of an earlier
connection. The payloads are built here from the contract text; no code is shared with Muninn."""

from __future__ import annotations

import hashlib

import pytest

from helpers import DEVICE, TOPIC, _field, metric, payload
from vor import sparkplug
from vor.stream import SampleCache

GROUP, EDGE = "Bifrost:Line1", "recipe-edge"
NBIRTH, NDEATH = f"spBv1.0/{GROUP}/NBIRTH/{EDGE}", f"spBv1.0/{GROUP}/NDEATH/{EDGE}"
STREAM, SHA = "0f8fad5b-d9cb-469f-a165-70867728950e", "ab" * 32


def bd_seq(n: int) -> bytes:
    return metric("bdSeq", n, datatype=4, status=None, quality=None)


def live(value: float, seq: int, **kw) -> bytes:
    return metric("Temp", value, **{"timestamp": 1000 + seq, "sample_stream": STREAM, "sample_seq": seq} | kw)


def replay(value: float | None, seq: int, **kw) -> bytes:
    return live(value, seq, **{"historical": True, "definition_sha256": SHA} | kw)


@pytest.fixture
def cache() -> SampleCache:
    c = SampleCache()
    c.on_message(NBIRTH, payload(0, bd_seq(3)))
    c.on_message(TOPIC, payload(1, live(200.0, 10)))
    return c


def temp(c: SampleCache):
    return c.get(GROUP, EDGE, DEVICE, "Temp")


def test_the_historical_flag_and_the_number_decode():
    m = sparkplug.decode(payload(1, replay(1.0, 2**53 - 1))).metrics[0]
    assert m.is_historical and m.properties["sample_seq"] == 2**53 - 1 and m.properties["sample_stream"] == STREAM
    assert not sparkplug.decode(payload(1, live(1.0, 0))).metrics[0].is_historical


def test_a_live_numbered_sample_is_the_current_value(cache):
    assert (temp(cache).value, temp(cache).source_timestamp) == (200.0, 1010)


@pytest.mark.parametrize("old", [replay(150.0, 4), replay(None, 4, is_null=True, missing_reason="read-timeout")])
def test_a_replayed_message_changes_nothing_but_counts_in_the_sequence(cache, old):
    before = temp(cache)
    cache.on_message(TOPIC, payload(2, old))
    assert temp(cache) == before and cache.missing_counts() == {}
    cache.on_message(TOPIC, payload(3, live(201.0, 11)))
    assert temp(cache).value == 201.0


def test_a_replay_is_recorded_as_refused_only_when_it_names_another_definition():
    definition = b'{"members":[]}'
    c = SampleCache()
    c.on_message(NBIRTH, payload(0, _field(1, 2, b"governed_definition") + _field(4, 0, 17) + _field(16, 2, definition)))
    c.on_message(TOPIC, payload(1, replay(150.0, 4, definition_sha256=hashlib.sha256(definition).hexdigest())))
    assert c.unused_messages() == {}
    c.on_message(TOPIC, payload(2, replay(150.0, 4)))
    c.on_message(TOPIC, payload(3, replay(150.0, 4, definition_sha256=None)))
    assert [(r.verdict, n) for r, n in c.unused_messages().items()] == [("malformed", 2)]
    assert temp(c) is None


def test_a_gap_seen_at_a_replayed_message_still_ends_the_session(cache):
    cache.on_message(TOPIC, payload(3, replay(150.0, 4)))
    assert temp(cache) is None


@pytest.mark.parametrize("metrics", [
    (live(1.0, 11, sample_stream=None),),
    (live(1.0, 11, sample_seq=None),),
    (live(1.0, 11, seq_type=8),),
    (live(1.0, 11, sample_stream=None, sample_seq=None, sampled_at=5),),
    (live(1.0, 11, sample_stream=STREAM.upper()),),
    (live(1.0, -1),),
    (live(1.0, 2**53),),
    (live(1.0, 11), metric("Rpm", 2.0)),
    (live(1.0, 11), metric("Rpm", 2.0, sample_stream=STREAM, sample_seq=12)),
    (live(1.0, 11), metric("Rpm", 2.0, sample_stream=STREAM, sample_seq=11, historical=True)),
])
def test_a_malformed_v2_message_gives_no_value_but_counts_in_the_sequence(cache, metrics):
    before = temp(cache)
    cache.on_message(TOPIC, payload(2, *metrics))
    assert temp(cache) == before and cache.get(GROUP, EDGE, DEVICE, "Rpm") is None
    assert [(r.verdict, n) for r, n in cache.unused_messages().items()] == [("malformed", 1)]
    cache.on_message(TOPIC, payload(3, live(201.0, 12)))
    assert temp(cache).value == 201.0


def test_the_late_will_of_an_earlier_connection_ends_nothing(cache):
    cache.on_message(NDEATH, payload(None, bd_seq(2)))
    assert temp(cache).value == 200.0
    cache.on_message(TOPIC, payload(2, live(201.0, 11)))
    assert temp(cache).value == 201.0


@pytest.mark.parametrize("death", [payload(None, bd_seq(3)), payload(None)])
def test_the_death_of_the_open_session_or_one_without_a_number_ends_it(cache, death):
    cache.on_message(NDEATH, death)
    assert temp(cache) is None


def test_after_vor_was_disconnected_any_death_ends_the_session(cache):
    cache.connected()
    assert temp(cache) is not None
    cache.on_message(NDEATH, payload(None, bd_seq(4)))   # the birth of session 4 was missed
    assert temp(cache) is None
