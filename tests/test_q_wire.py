"""Muninn's Q-wire contract v1 on Vor's side (docs/contracts/upstream/q-wire.md): explicit missing readings.

The payloads are built here from the contract text as Eclipse Tahu writes them (Metric.is_null in field 7, no value
slot, the String property missing_reason, UInt32 ua_statuscode in the long slot); no code is shared with Muninn.
One case per row of the missing-reasons table, a normal metric, a Bad metric with a value and a Bad metric with no
value; then the W5 sequence normal -> missing -> normal and a data message that omits the key.
"""

from __future__ import annotations

import pytest

from helpers import DEVICE, TOPIC, metric, payload
from test_refusal_table import VALUE, World, reason
from vor import sparkplug
from vor.stream import MISSING_REASONS, SampleCache

GROUP, EDGE = "Bifrost:Line1", "recipe-edge"
NBIRTH, NDATA = f"spBv1.0/{GROUP}/NBIRTH/{EDGE}", f"spBv1.0/{GROUP}/NDATA/{EDGE}"
DBIRTH = TOPIC.replace("DDATA", "DBIRTH")
BAD = 0x80310000  # severity bits 10: Bad
TS, SERVER = 1_000_000, 1_000_100

# One case per row of the missing-reasons table. Each carries only what Muninn received (W3, W4): no DataValue on a
# failed or timed-out read, no StatusCode on status-absent, a Bad status on value-absent, a Good status and a value
# of the wrong type (not sent) on type-mismatch.
ROWS = {
    "read-failed": dict(status=None, quality=None, timestamp=None, server=None),
    "read-timeout": dict(status=None, quality=None, timestamp=None, server=None),
    "status-absent": dict(status=None, quality=None, timestamp=TS, server=SERVER),
    "value-absent": dict(status=BAD, quality=0, timestamp=TS, server=SERVER),
    "type-mismatch": dict(status=0, quality=192, timestamp=TS, server=SERVER),
    # The two reasons of Q-wire v3 (W32): the equipment offers no variable with the name, or several.
    "member-absent": dict(status=None, quality=None, timestamp=None, server=None),
    "duplicate-name": dict(status=None, quality=None, timestamp=None, server=None),
}


def missing(name: str, reason_: str | None, **row) -> bytes:
    return metric(name, None, is_null=True, missing_reason=reason_, **row)


def session(c: SampleCache, *messages) -> None:
    """An NBIRTH (seq 0), then one DDATA per item with the next seq; an item is a metric or a tuple of metrics."""
    c.on_message(NBIRTH, payload(0))
    for seq, metrics in enumerate(messages, start=1):
        c.on_message(TOPIC, payload(seq, *(metrics if isinstance(metrics, tuple) else (metrics,))))


# --- decoding -------------------------------------------------------------------------------------------------------

def test_the_table_in_this_test_is_the_contract_table():
    assert tuple(ROWS) == MISSING_REASONS


@pytest.mark.parametrize("why", list(ROWS))
def test_each_missing_reason_decodes_as_a_null_metric_with_its_reason(why):
    m = sparkplug.decode(payload(1, missing("Temp", why, **ROWS[why]))).metrics[0]
    assert (m.name, m.datatype, m.is_null, m.value) == ("Temp", sparkplug.DOUBLE, True, None)
    assert m.properties["missing_reason"] == why
    row = ROWS[why]
    assert ("ua_statuscode" in m.properties) == (row["status"] is not None)
    assert ("Quality" in m.properties) == (row["status"] is not None)
    assert m.properties.get("ua_statuscode") == row["status"]
    assert m.timestamp == row["timestamp"] and m.properties.get("ua_server_timestamp") == row["server"]


def test_a_normal_metric_carries_a_value_and_no_missing_reason():
    m = sparkplug.decode(payload(1, metric("Temp", 201.5, timestamp=TS, server=SERVER))).metrics[0]
    assert (m.is_null, m.value, m.timestamp) == (False, 201.5, TS)
    assert m.properties == {"Quality": 192, "ua_statuscode": 0, "ua_server_timestamp": SERVER}


def test_a_bad_metric_with_a_value_is_not_missing():
    m = sparkplug.decode(payload(1, metric("Temp", 201.5, timestamp=TS, server=SERVER, status=BAD, quality=0)))
    m = m.metrics[0]
    assert (m.is_null, m.value, m.properties["ua_statuscode"]) == (False, 201.5, BAD)
    assert "missing_reason" not in m.properties


def test_a_bad_metric_with_no_value_is_missing_and_keeps_its_status_and_timestamps():
    """The W4 example: is_null, missing_reason value-absent, the Bad code and its timestamps."""
    m = sparkplug.decode(payload(1, missing("Temp", "value-absent", status=BAD, quality=0, timestamp=TS,
                                            server=SERVER))).metrics[0]
    assert (m.is_null, m.value, m.timestamp) == (True, None, TS)
    assert m.properties == {"Quality": 0, "ua_statuscode": BAD, "ua_server_timestamp": SERVER,
                            "missing_reason": "value-absent"}


# --- the cache ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("why", list(ROWS))
def test_each_missing_reason_is_cached_as_missing_without_a_value(why):
    c = SampleCache(clock_ms=lambda: 7)
    session(c, metric("Temp", 201.5, timestamp=TS - 10), missing("Temp", why, **ROWS[why]))
    s = c.get(GROUP, EDGE, DEVICE, "Temp")
    assert (s.missing, s.missing_reason, s.value, s.seq) == (True, why, None, 2)
    assert (s.status_code, s.source_timestamp, s.server_timestamp) == (
        ROWS[why]["status"], ROWS[why]["timestamp"], ROWS[why]["server"])
    assert c.missing_counts() == {why: 1}


def test_a_missing_metric_drops_only_its_own_key():
    c = SampleCache(clock_ms=lambda: 7)
    session(c, (metric("Temp", 201.5, timestamp=TS), metric("Rpm", 900.0, timestamp=TS)),
            missing("Temp", "read-failed", status=None, quality=None))
    assert c.get(GROUP, EDGE, DEVICE, "Temp").value is None
    assert c.get(GROUP, EDGE, DEVICE, "Rpm").value == 900.0


def test_a_missing_metric_at_device_birth_is_cached_as_missing():
    """W7: a member that cannot be read at birth is declared in DBIRTH as a missing metric."""
    c = SampleCache(clock_ms=lambda: 7)
    c.on_message(NBIRTH, payload(0))
    c.on_message(DBIRTH, payload(1, missing("Temp", "read-failed", status=None, quality=None)))
    s = c.get(GROUP, EDGE, DEVICE, "Temp")
    assert (s.missing, s.missing_reason, s.value) == (True, "read-failed", None)


def test_node_data_that_omits_a_key_keeps_the_previous_sample_and_its_timestamps():
    c = SampleCache(clock_ms=iter([10, 20, 30]).__next__)
    c.on_message(NBIRTH, payload(0))
    c.on_message(NDATA, payload(1, metric("Temp", 5.0, timestamp=TS, server=SERVER)))
    before = c.get(GROUP, EDGE, None, "Temp")
    c.on_message(NDATA, payload(2, metric("Rpm", 900.0, timestamp=TS + 1000)))
    after = c.get(GROUP, EDGE, None, "Temp")
    assert after == before  # same value, timestamps, received time and seq: nothing restamped
    assert (after.source_timestamp, after.server_timestamp, after.received_at, after.seq) == (TS, SERVER, 20, 1)


def test_missing_readings_are_counted_by_raw_reason():
    c = SampleCache(clock_ms=lambda: 7)
    session(c, missing("Temp", "read-failed", status=None, quality=None),
            missing("Temp", "read-failed", status=None, quality=None),
            missing("Rpm", "value-absent", status=BAD, quality=0),
            missing("Temp", "disk-on-fire", status=None, quality=None),
            missing("Temp", None, status=None, quality=None),
            metric("Temp", 201.5, timestamp=TS))
    assert c.missing_counts() == {"read-failed": 2, "value-absent": 1, "disk-on-fire": 1, None: 1}


def test_missing_metrics_outside_a_session_are_not_counted():
    c = SampleCache(clock_ms=lambda: 7)
    c.on_message(TOPIC, payload(4, missing("Temp", "read-failed", status=None, quality=None)))
    assert c.missing_counts() == {} and c.get(GROUP, EDGE, DEVICE, "Temp") is None


# --- the verdict ----------------------------------------------------------------------------------------------------

def start(w: World) -> None:
    w.cache.on_message(NBIRTH, payload(0))


def normal(w: World, seq: int, value: float = VALUE, age: int = 500) -> None:
    w.cache.on_message(TOPIC, payload(seq, metric("Temp", value, timestamp=w.now - age, server=w.now - age + 100)))


@pytest.mark.parametrize("why", list(ROWS))
def test_each_missing_reason_is_refused_sample_unknown(tmp_path, why):
    w = World(tmp_path)
    start(w)
    row = dict(ROWS[why])
    for k in ("timestamp", "server"):
        row[k] = None if row[k] is None else w.now - 500
    w.cache.on_message(TOPIC, payload(1, missing("Temp", why, **row)))
    out = w.read()
    assert reason(out) == "sample-unknown"
    ev = out["verdict"]["evidence"]
    assert (ev["missing"], ev["missingReason"], ev["missingReasonKnown"]) == (True, why, True)
    assert ev["hasStatusCode"] == (row["status"] is not None)


def test_bad_and_missing_together_is_sample_unknown_not_bad_quality(tmp_path):
    w = World(tmp_path)
    start(w)
    w.cache.on_message(TOPIC, payload(1, missing("Temp", "value-absent", status=BAD, quality=0,
                                                 timestamp=w.now - 500, server=w.now - 400)))
    out = w.read()
    assert reason(out) == "sample-unknown"
    assert out["verdict"]["evidence"]["ua_statuscode"] == f"0x{BAD:08X}"


def test_a_bad_reading_with_a_value_stays_bad_quality(tmp_path):
    w = World(tmp_path)
    start(w)
    w.cache.on_message(TOPIC, payload(1, metric("Temp", VALUE, status=BAD, quality=0, timestamp=w.now - 500,
                                                server=w.now - 400)))
    assert reason(w.read()) == "bad-quality"


def test_normal_then_missing_then_normal_for_one_key(tmp_path):
    """W5: the missing reading stops the previous value at once; the next normal reading is usable again."""
    w = World(tmp_path)
    start(w)
    normal(w, 1)
    first = w.read()
    assert first["verdict"]["usable"] and first["answer"]["sample"]["value"] == VALUE
    w.cache.on_message(TOPIC, payload(2, missing("Temp", "read-failed", status=None, quality=None)))
    refused = w.read()
    assert reason(refused) == "sample-unknown" and refused["verdict"]["evidence"]["missingReason"] == "read-failed"
    normal(w, 3, value=218.5, age=100)
    again = w.read()
    assert again["verdict"]["usable"] and again["answer"]["sample"]["value"] == 218.5
    assert w.cache.missing_counts() == {"read-failed": 1}


def test_data_that_omits_the_key_keeps_its_timestamp_and_turns_stale_after_the_maximum_age(tmp_path):
    """W5: no new reading. The previous sample is kept with its previous timestamps and refused stale once its
    source timestamp is older than maxAgeMs (5000), at 5001 ms."""
    w = World(tmp_path)
    start(w)
    sampled = w.now - 500
    w.cache.on_message(TOPIC, payload(1, metric("Temp", VALUE, timestamp=sampled, server=sampled + 100)))
    before = w.cache.get(GROUP, EDGE, DEVICE, "Temp")
    restamped = 0
    for seq, later in enumerate((1000, 3000, 4500), start=2):
        w.now = sampled + later  # the receive clock moves on with each message
        w.cache.on_message(TOPIC, payload(seq, metric("Rpm", 900.0, timestamp=sampled + later)))
        s = w.cache.get(GROUP, EDGE, DEVICE, "Temp")
        restamped += (s.source_timestamp, s.server_timestamp) != (before.source_timestamp, before.server_timestamp)
        assert s == before
    assert restamped == 0
    at_limit = w.read(now=sampled + 5000)
    assert at_limit["verdict"]["usable"] and at_limit["answer"]["sample"]["sourceTimestamp"] == sampled
    out = w.read(now=sampled + 5001)
    assert reason(out) == "stale"
    assert out["verdict"]["evidence"]["ageMs"] == 5001 and out["verdict"]["evidence"]["evaluatedTimestamp"] == sampled


def test_an_unknown_missing_reason_is_missing_and_keeps_the_raw_string(tmp_path):
    w = World(tmp_path)
    start(w)
    normal(w, 1)
    w.cache.on_message(TOPIC, payload(2, missing("Temp", "Read-Failed ", status=0, quality=192,
                                                 timestamp=w.now - 100, server=w.now - 50)))
    out = w.read()
    assert reason(out) == "sample-unknown"
    ev = out["verdict"]["evidence"]
    assert (ev["missing"], ev["missingReason"], ev["missingReasonKnown"]) == (True, "Read-Failed ", False)
    assert w.cache.missing_counts() == {"Read-Failed ": 1}


def test_a_null_metric_without_a_reason_is_missing(tmp_path):
    w = World(tmp_path)
    start(w)
    normal(w, 1)
    w.cache.on_message(TOPIC, payload(2, missing("Temp", None, timestamp=w.now - 100, server=w.now - 50)))
    out = w.read()
    assert reason(out) == "sample-unknown"
    assert (out["verdict"]["evidence"]["missingReason"], out["verdict"]["evidence"]["missingReasonKnown"]) == (
        None, False)


def test_a_missing_reason_on_a_metric_that_is_not_null_is_read_as_missing(tmp_path):
    """W2 puts missing_reason only on null metrics; a value next to one is not trusted (fail closed)."""
    w = World(tmp_path)
    start(w)
    w.cache.on_message(TOPIC, payload(1, metric("Temp", VALUE, missing_reason="type-mismatch",
                                                timestamp=w.now - 100, server=w.now - 50)))
    assert w.cache.get(GROUP, EDGE, DEVICE, "Temp").value is None
    assert reason(w.read()) == "sample-unknown"


def test_a_sample_without_a_status_code_is_still_sample_unknown(tmp_path):
    w = World(tmp_path)
    start(w)
    w.cache.on_message(TOPIC, payload(1, metric("Temp", VALUE, status=None, quality=None, timestamp=w.now - 100,
                                                server=w.now - 50)))
    out = w.read()
    assert reason(out) == "sample-unknown" and out["verdict"]["evidence"]["hasStatusCode"] is False
    assert "missing" not in out["verdict"]["evidence"]
