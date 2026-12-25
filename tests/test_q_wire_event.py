"""Muninn's joining results on Vor's side (docs/contracts/upstream/q-wire-event-v2.md, a draft): nothing of such a
device is a current value, and a message that breaks the contract or is not understood is recorded.

Every message of the shared cases is encoded here with this file's own code; none is shared with Muninn."""

from __future__ import annotations

import json
import struct
from collections import Counter

import pytest

from helpers import DEVICE, TOPIC, _field, metric, payload, prop
from test_contract_pins import PINS, ROOT
from vor.stream import SampleCache

CASES = json.loads((ROOT / "docs/contracts/upstream/q-wire-event-v2-cases.json").read_text(encoding="utf-8"))
MESSAGES = {m["id"]: m for m in CASES["messages"]}
GROUP, EDGE = "Bifrost:Line1", "recipe-edge"
NBIRTH, DBIRTH = f"spBv1.0/{GROUP}/NBIRTH/{EDGE}", TOPIC.replace("DDATA", "DBIRTH")
CODES = {"Int32": 3, "Int64": 4, "UInt32": 7, "UInt64": 8, "Double": 10, "Boolean": 11, "String": 12, "DateTime": 13}


def encode(m: dict) -> bytes:
    """A metric of the shared cases as a Sparkplug B Metric."""
    code, value = CODES[m["type"]], m.get("value")
    body = _field(1, 2, m["name"].encode())
    if "timestamp" in m:
        body += _field(3, 0, m["timestamp"])
    body += _field(4, 0, code)
    if m.get("is_historical"):
        body += _field(5, 0, 1)
    if m.get("is_null"):
        body += _field(7, 0, 1)
    if m.get("properties"):
        props = m["properties"]
        body += _field(9, 2, b"".join(_field(1, 2, k.encode()) for k in props) + b"".join(
            _field(2, 2, prop(CODES[p["type"]], p["value"] if p["type"] == "String" else p["value"] & (2**64 - 1)))
            for p in props.values()))
    if value is None:
        return body
    if code == 10:
        return body + _field(13, 1, struct.pack("<d", value))
    if code == 11:
        return body + _field(14, 0, int(value))
    if code == 12:
        return body + _field(15, 2, value.encode("utf-8"))
    return body + (_field(10, 0, value & (2**32 - 1)) if code in (3, 7) else _field(11, 0, value & (2**64 - 1)))


def ddata(seq: int, message: dict | str) -> bytes:
    metrics = MESSAGES[message]["metrics"] if isinstance(message, str) else message["metrics"]
    return payload(seq, *map(encode, metrics))


def nbirth(definition: str = CASES["governed_definition"]) -> bytes:
    raw = definition.encode("utf-8")
    return payload(0, _field(1, 2, b"governed_definition") + _field(4, 0, 17) + _field(16, 2, raw))


def nothing_cached(c: SampleCache) -> bool:
    return not c._samples and c.missing_counts() == {}


def recorded(c: SampleCache) -> Counter:
    """How many messages were recorded, by verdict."""
    out = Counter()
    for r, n in c.unused_messages().items():
        assert (r.group, r.edge, r.device) == (GROUP, EDGE, DEVICE) and r.reason
        out[r.verdict] += n
    return out


@pytest.fixture
def cache() -> SampleCache:
    c = SampleCache()
    c.on_message(NBIRTH, nbirth())
    c.on_message(DBIRTH, payload(1, *map(encode, CASES["dbirth"])))
    return c


def test_the_cases_belong_to_the_pinned_contract():
    pin = next(c for c in PINS["contracts"] if c["name"] == "q-wire-event-v2")
    assert CASES["contract_sha256"] == pin["sha256"] and len(MESSAGES) == 78


def test_the_birth_declares_and_gives_no_value(cache):
    assert nothing_cached(cache) and recorded(cache) == {}


@pytest.mark.parametrize("case", CASES["messages"], ids=lambda c: c["id"])
def test_a_message_gives_no_value_counts_in_the_sequence_and_is_judged(cache, case):
    cache.on_message(TOPIC, ddata(2, case))
    assert nothing_cached(cache)
    assert recorded(cache) == ({} if case["expect"] == "accepted" else {case["expect"]: 1})
    cache.on_message(TOPIC, ddata(3, "stream-absent-from-one"))   # judged only when the seq before it counted
    assert recorded(cache)["malformed"] == 1 + (case["expect"] == "malformed")


@pytest.mark.parametrize("case", CASES["sets"], ids=lambda c: c["id"])
def test_the_messages_of_a_set_are_judged_one_by_one(cache, case):
    for seq, message in enumerate(case["messages"], 2):
        cache.on_message(TOPIC, ddata(seq, message))
    got = recorded(cache)
    assert nothing_cached(cache)
    assert (got["malformed"], got["not-understood"]) == (case["refused"], len(case["not_understood"]))


def test_a_plain_message_after_such_a_birth_is_not_a_current_value(cache):
    cache.on_message(TOPIC, payload(2, metric("Temp", 200.0, timestamp=1)))
    assert nothing_cached(cache) and recorded(cache) == {"malformed": 1}


def test_a_birth_with_record_kind_on_one_metric_only_is_enough():
    c = SampleCache()
    c.on_message(NBIRTH, nbirth())
    c.on_message(DBIRTH, payload(1, metric("Temp", 200.0, timestamp=1), encode(CASES["dbirth"][0])))
    c.on_message(TOPIC, payload(2, metric("Temp", 201.0, timestamp=2)))
    assert nothing_cached(c)


def test_a_result_of_a_device_whose_birth_did_not_say_so_takes_the_old_values_away():
    c = SampleCache()
    c.on_message(NBIRTH, nbirth())
    c.on_message(DBIRTH, payload(1, metric("Torque", 1.0, timestamp=1)))
    assert c.get(GROUP, EDGE, DEVICE, "Torque").value == 1.0
    c.on_message(TOPIC, ddata(2, "result-complete"))
    c.on_message(TOPIC, payload(3, metric("Torque", 2.0, timestamp=2)))
    assert c.get(GROUP, EDGE, DEVICE, "Torque") is None


def test_another_device_of_the_edge_keeps_its_values(cache):
    other = TOPIC.replace(DEVICE, "synthetic-site:line1:mixer2")
    cache.on_message(other.replace("DDATA", "DBIRTH"), payload(2, metric("Temp", 200.0, timestamp=1)))
    cache.on_message(TOPIC, ddata(3, "result-complete"))
    cache.on_message(other, payload(4, metric("Temp", 201.0, timestamp=2)))
    assert cache.get(GROUP, EDGE, "synthetic-site:line1:mixer2", "Temp").value == 201.0
    assert cache.get(GROUP, EDGE, DEVICE, "Torque") is None


def test_a_new_birth_without_record_kind_makes_it_a_device_with_current_values_again(cache):
    cache.on_message(DBIRTH, payload(2, metric("Temp", 200.0, timestamp=1)))
    cache.on_message(TOPIC, payload(3, metric("Temp", 201.0, timestamp=2)))
    assert cache.get(GROUP, EDGE, DEVICE, "Temp").value == 201.0


@pytest.mark.parametrize("definition", ["", "[]", "{", '{"members":[{"name":"ResultId"}]}', '{"members":{}}'])
def test_a_result_cannot_be_checked_without_a_readable_definition(definition):
    c = SampleCache()
    c.on_message(NBIRTH, nbirth(definition))
    c.on_message(DBIRTH, payload(1, *map(encode, CASES["dbirth"])))
    c.on_message(TOPIC, ddata(2, "result-complete"))
    assert nothing_cached(c) and recorded(c) == {"malformed": 1}


def test_a_message_without_metrics_or_with_an_unreadable_value_is_malformed(cache):
    cache.on_message(TOPIC, payload(2))
    broken = [dict(m) for m in MESSAGES["result-complete"]["metrics"]]
    del broken[0]["value"]   # neither a value nor is_null
    cache.on_message(TOPIC, ddata(3, {"metrics": broken}))
    assert nothing_cached(cache) and recorded(cache) == {"malformed": 2}


def test_the_first_message_of_a_kind_is_logged_and_the_rest_are_counted(cache, caplog):
    for seq in (2, 3, 4):
        cache.on_message(TOPIC, ddata(seq, "stream-differs"))
    assert recorded(cache) == {"malformed": 3}
    assert [r.levelname for r in caplog.records] == ["WARNING"] and DEVICE in caplog.text
