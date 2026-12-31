"""Muninn's Q-wire v3 and session contract (docs/contracts/upstream/q-wire-v3.md, q-wire-session.md) on Vor's side:
a substitute time is no source timestamp (W28), data after a DDEATH is not used (SB19), and the birth number of
metric 0 is not required (SB18) but says, where it is there, which birth a message belongs to (SB24). The payloads are built here from the contract text; no code is shared with Muninn."""

from __future__ import annotations

import pytest

from helpers import DEVICE, TOPIC, metric, payload, prop
from test_q_wire_event import CASES, ddata, encode, nbirth, nothing_cached, recorded
from test_refusal_table import VALUE, World, reason
from vor.stream import SampleCache

GROUP, EDGE = "Bifrost:Line1", "recipe-edge"
NBIRTH, NDEATH = f"spBv1.0/{GROUP}/NBIRTH/{EDGE}", f"spBv1.0/{GROUP}/NDEATH/{EDGE}"
DBIRTH, DDEATH = TOPIC.replace("DDATA", "DBIRTH"), TOPIC.replace("DDATA", "DDEATH")
MARK = ("timestamp_origin", prop(12, "muninn-read-start"))
BIRTH = [("birth_stream", prop(12, "0f8fad5b-d9cb-469f-a165-70867728950e")), ("birth_seq", prop(4, 7))]


def temp(c: SampleCache, device: str | None = DEVICE):
    return c.get(GROUP, EDGE, device, "Temp")


def cached(m: bytes) -> SampleCache:
    c = SampleCache()
    c.on_message(NBIRTH, payload(0))
    c.on_message(TOPIC, payload(1, m))
    return c


# --- W28: the substitute time ---------------------------------------------------------------------------------------

def test_a_marked_metric_keeps_everything_but_its_source_timestamp():
    c = cached(metric("Temp", 7.5, timestamp=1000, server=1100, extra=[MARK]))
    s = temp(c)
    assert (s.value, s.status_code, s.quality, s.server_timestamp, s.missing) == (7.5, 0, 192, 1100, False)
    assert s.source_timestamp is None and c.timestamp_faults() == {}


def test_a_marked_missing_reading_keeps_its_reason():
    c = cached(metric("Temp", None, is_null=True, missing_reason="read-timeout", timestamp=1000, extra=[MARK]))
    assert (temp(c).missing_reason, temp(c).source_timestamp) == ("read-timeout", None)
    assert c.missing_counts() == {"read-timeout": 1}


@pytest.mark.parametrize("extra,timestamp,why", [
    ([("timestamp_origin", prop(12, "somebody-else"))], 1000, "unknown value"),
    ([("timestamp_origin", prop(4, 1))], 1000, "unknown value"),
    ([MARK, MARK], 1000, "repeated"),
    ([MARK], None, "no timestamp"),
])
def test_a_broken_mark_still_means_no_source_timestamp_and_is_recorded(extra, timestamp, why):
    c = cached(metric("Temp", 7.5, timestamp=timestamp, extra=extra))
    assert (temp(c).value, temp(c).source_timestamp) == (7.5, None)
    assert c.timestamp_faults() == {(GROUP, EDGE, DEVICE, "Temp", why): 1}


def test_the_mark_is_read_per_metric():
    c = SampleCache()
    c.on_message(NBIRTH, payload(0))
    c.on_message(TOPIC, payload(1, metric("Temp", 1.0, timestamp=1000, extra=[MARK]), metric("Other", 2.0, timestamp=1000)))
    assert temp(c).source_timestamp is None and c.get(GROUP, EDGE, DEVICE, "Other").source_timestamp == 1000


def test_a_marked_reading_is_refused_sample_unknown_and_a_normal_one_is_used_again(tmp_path):
    w = World(tmp_path)
    w.cache.on_message(NBIRTH, payload(0))
    now = w.now
    w.cache.on_message(TOPIC, payload(1, metric("Temp", VALUE, timestamp=now - 10, server=now - 10, extra=[MARK])))
    out = w.read()
    assert reason(out) == "sample-unknown" and out["verdict"]["evidence"]["hasSourceTimestamp"] is False
    w.cache.on_message(TOPIC, payload(2, metric("Temp", VALUE, timestamp=now - 10, server=now - 10)))
    assert w.read()["verdict"]["usable"] is True


# --- SB19: after a DDEATH -------------------------------------------------------------------------------------------

def value(v: float) -> bytes:
    return metric("Temp", v, timestamp=1000)


def dead() -> SampleCache:
    c = SampleCache()
    c.on_message(NBIRTH, payload(0))
    c.on_message(DBIRTH, payload(1, value(1.0)))
    # Muninn's DDEATH names the first member with is_null set (SB11): no reading.
    c.on_message(DDEATH, payload(2, metric("Temp", None, is_null=True, status=None, quality=None)))
    return c


def test_a_device_death_gives_no_reading_and_no_missing_reading():
    c = dead()
    assert temp(c) is None and c.missing_counts() == {}


def test_data_after_a_device_death_is_not_used_but_counts_in_the_sequence():
    c = dead()
    c.on_message(TOPIC, payload(3, value(2.0)))
    assert temp(c) is None and recorded(c) == {"device-dead": 1}
    c.on_message(TOPIC + "-2", payload(4, value(5.0)))
    assert temp(c, DEVICE + "-2").value == 5.0


def test_a_device_death_leaves_another_device_and_the_node_alone():
    c = dead()
    c.on_message(TOPIC + "-2", payload(3, value(2.0)))
    c.on_message(f"spBv1.0/{GROUP}/NDATA/{EDGE}", payload(4, value(5.0)))
    assert temp(c, DEVICE + "-2").value == 2.0 and temp(c, None).value == 5.0
    assert c.unused_messages() == {}


@pytest.mark.parametrize("between", [[], [(NDEATH, payload(None))]])
def test_only_its_own_birth_brings_a_dead_device_back(between):
    c = dead()
    for topic, data in between + [(NBIRTH, payload(0)), (TOPIC, payload(1, value(2.0)))]:
        c.on_message(topic, data)
    assert temp(c) is None and recorded(c) == {"device-dead": 1}
    c.on_message(DBIRTH, payload(2, value(3.0)))
    assert temp(c).value == 3.0


def born(seq: int, stream: str = "0f8fad5b-d9cb-469f-a165-70867728950e", **more) -> bytes:
    return metric("Temp", 1.0, timestamp=1000, extra=[("birth_stream", prop(12, stream)), ("birth_seq", prop(4, seq))], **more)


def test_a_death_in_a_closed_session_is_remembered():
    c = SampleCache()
    for topic, data in [(NBIRTH, payload(0, born(7))), (DBIRTH, payload(1, born(7))), (TOPIC, payload(5, value(1.0))),
                        (DDEATH, payload(6, born(7))), (NBIRTH, payload(0, born(8))), (TOPIC, payload(1, value(2.0)))]:
        c.on_message(topic, data)
    assert temp(c) is None and recorded(c) == {"device-dead": 1}


def test_a_broken_mark_of_a_dead_device_is_recorded():
    c = dead()
    c.on_message(TOPIC, payload(3, metric("Temp", 1.0, timestamp=1000, extra=[("timestamp_origin", prop(12, "x"))])))
    assert c.timestamp_faults() == {(GROUP, EDGE, DEVICE, "Temp", "unknown value"): 1}


def test_a_birth_from_before_the_death_does_not_bring_the_device_back():
    c = SampleCache()
    for topic, data in [(NBIRTH, payload(0, born(7))), (DBIRTH, payload(1, born(7))), (DDEATH, payload(2, born(7))),
                        (NBIRTH, payload(0, born(8))), (DBIRTH, payload(1, born(7)))]:
        c.on_message(topic, data)
    assert temp(c) is None
    c.on_message(DBIRTH, payload(1, born(8)))
    assert temp(c).value == 1.0


@pytest.mark.parametrize("faulty", [
    [("birth_seq", prop(4, 7))], [("birth_stream", prop(12, "0F8FAD5B-d9cb-469f-a165-70867728950e")), ("birth_seq", prop(4, 7))],
    [("birth_stream", prop(12, "0f8fad5b-d9cb-469f-a165-70867728950e")), ("birth_seq", prop(8, 7))],
    [("birth_stream", prop(12, "0f8fad5b-d9cb-469f-a165-70867728950e")), ("birth_seq", prop(4, 0))],
    BIRTH + [("birth_seq", prop(4, 7))]])
def test_a_faulty_number_is_no_earlier_birth(faulty):
    c = SampleCache()
    c.on_message(NBIRTH, payload(0, born(8)))
    c.on_message(DBIRTH, payload(1, born(8)))
    c.on_message(DDEATH, payload(2, metric("Temp", None, is_null=True, extra=faulty)))
    assert temp(c) is None


def test_a_broken_mark_of_a_replay_is_recorded_and_the_replay_not_used():
    c = SampleCache()
    c.on_message(NBIRTH, nbirth())
    sha = next(iter(c._definitions.values())).sha256
    c.on_message(TOPIC, payload(1, metric("Temp", 1.0, timestamp=1000, historical=True, sample_seq=1, definition_sha256=sha,
                                          sample_stream="0f8fad5b-d9cb-469f-a165-70867728950e", extra=[MARK, MARK])))
    assert temp(c) is None and c.unused_messages() == {}
    assert c.timestamp_faults() == {(GROUP, EDGE, DEVICE, "Temp", "repeated"): 1}


# --- SB18: the birth number -----------------------------------------------------------------------------------------

def test_the_birth_number_on_metric_0_changes_no_reading():
    c = cached(metric("Temp", 7.5, timestamp=1000, extra=BIRTH))
    assert (temp(c).value, temp(c).source_timestamp, c.unused_messages()) == (7.5, 1000, {})


def test_the_birth_number_on_metric_0_of_a_joining_record_is_not_malformed():
    accepted = next(m for m in CASES["messages"] if m["expect"] == "accepted")
    metrics = [dict(m) for m in accepted["metrics"]]
    metrics[0]["properties"] = metrics[0]["properties"] | {
        "birth_stream": {"type": "String", "value": "0f8fad5b-d9cb-469f-a165-70867728950e"},
        "birth_seq": {"type": "Int64", "value": 7}}
    c = SampleCache()
    c.on_message(NBIRTH, nbirth())
    c.on_message(DBIRTH, payload(1, *map(encode, CASES["dbirth"])))
    c.on_message(TOPIC, ddata(2, {"metrics": metrics}))
    assert nothing_cached(c) and recorded(c) == {}


def run(*steps):
    c = SampleCache()
    for topic, data in steps:
        c.on_message(topic, data)
    return c


def test_a_broken_mark_is_recorded_whatever_the_seq_says():
    bad = metric("Temp", 1.0, timestamp=1000, extra=[("timestamp_origin", prop(12, "x"))])
    c = run((NBIRTH, payload(0, born(7))), (DBIRTH, payload(1, born(7))), (TOPIC, payload(3, bad)), (TOPIC, payload(4, bad)))
    assert sum(c.timestamp_faults().values()) == 2


def test_a_birth_of_the_same_node_birth_does_not_bring_a_dead_device_back():
    c = run((NBIRTH, payload(0, born(7))), (DDEATH, payload(1, born(7))), (DBIRTH, payload(2, born(7))))
    assert temp(c) is None
    c.on_message(NBIRTH, payload(0, born(8)))
    c.on_message(DBIRTH, payload(1, born(8)))
    assert temp(c).value == 1.0


# --- SB24: which birth a message belongs to -------------------------------------------------------------------------

B = "7c9e6679-7425-40de-944b-e07fc1f90ae7"   # another stream
NDATA = f"spBv1.0/{GROUP}/NDATA/{EDGE}"


def n(kind, seq, birth, stream="0f8fad5b-d9cb-469f-a165-70867728950e", v=1.0, **more):
    """One message with a birth number; its value is ``v``."""
    m = metric("Temp", v, timestamp=1000, extra=[("birth_stream", prop(12, stream)), ("birth_seq", prop(4, birth))], **more)
    return kind, payload(seq, m)


def alive(birth, stream="0f8fad5b-d9cb-469f-a165-70867728950e", v=1.0):
    return [n(NBIRTH, 0, birth, stream), n(DBIRTH, 1, birth, stream, v)]


@pytest.mark.parametrize("first,then", [([(10, None)], (11, None)), ([(10, None)], (1, B)), ([(10, None), (11, None)], (12, None)),
                                        ([(10, None), (11, None)], (1, B))])
@pytest.mark.parametrize("kind", [NBIRTH, DBIRTH, TOPIC, NDATA, DDEATH])
@pytest.mark.parametrize("seq", [0, 2, 9])
def test_a_message_of_an_earlier_birth_changes_nothing(first, then, kind, seq):
    named = lambda b: (b[0], b[1] or "0f8fad5b-d9cb-469f-a165-70867728950e")
    c = run(*[s for b in first for s in alive(*named(b))], *alive(*named(then), v=5.0), n(kind, seq, 10, v=9.0))
    assert temp(c).value == 5.0 and temp(c, None) is None
    assert [(u.verdict, count) for u, count in c.unused_messages().items()] == [("earlier-birth", 1)]
    c.on_message(*n(TOPIC, 2, *named(then), v=6.0))   # the seq of the current birth goes on
    assert temp(c).value == 6.0


def test_an_earlier_birth_with_a_record_kind_does_not_change_the_kind_of_the_device():
    late = metric("Temp", 9.0, extra=[("birth_stream", prop(12, "0f8fad5b-d9cb-469f-a165-70867728950e")), ("birth_seq", prop(4, 10)),
                                      ("record_kind", prop(12, "joining"))])
    c = run(*alive(10), *alive(11), (DBIRTH, payload(2, late)), n(TOPIC, 2, 11, v=6.0))
    assert temp(c).value == 6.0


def test_an_earlier_death_does_not_wait_for_a_birth_of_the_device():
    c = run(*alive(10), n(NBIRTH, 0, 11), n(DDEATH, 2, 10), n(DBIRTH, 1, 11, v=3.0))
    assert temp(c).value == 3.0


@pytest.mark.parametrize("kind", [DBIRTH, TOPIC, NDATA, DDEATH])
def test_a_message_of_a_birth_not_seen_yet_closes_the_session(kind):
    c = run(*alive(10), n(kind, 2, 12, v=9.0), n(TOPIC, 3, 10), n(NBIRTH, 0, 11), n(DBIRTH, 1, 11), n(TOPIC, 2, 11))
    assert temp(c) is None and temp(c, None) is None, "birth 11 is earlier than 12"
    for step in alive(13, v=4.0):
        c.on_message(*step)
    assert temp(c).value == 4.0


def test_the_missed_birth_itself_opens_the_session_again():
    c = run(*alive(10), n(DBIRTH, 1, 11, v=9.0), *alive(11, v=4.0))
    assert temp(c).value == 4.0


def test_a_birth_that_cannot_be_compared_opens_the_session_again():
    for latest in (alive(1, B, v=4.0), [(NBIRTH, payload(0)), (DBIRTH, payload(1, value(4.0)))]):
        c = run(*alive(10), n(TOPIC, 2, 12), *latest)
        assert temp(c).value == 4.0


@pytest.mark.parametrize("births", [1, 2])
def test_a_device_that_died_under_a_birth_not_seen_yet_stays_dead_in_it(births):
    # Codex, S17: the death overtakes the NBIRTH, the DBIRTH and the DATA of its own birth
    c = run(*alive(10), n(DDEATH, 3, 11), *alive(11) * births, n(TOPIC, 2, 11))
    assert temp(c) is None
    for step in alive(12, v=4.0):
        c.on_message(*step)
    assert temp(c).value == 4.0


def test_a_death_of_another_stream_before_its_birth_keeps_the_device_dead():
    c = run(*alive(10), n(DDEATH, 3, 1, B), *alive(1, B), n(TOPIC, 2, 1, B))
    assert temp(c) is None


def test_a_late_death_of_the_current_birth_does_not_hide_the_one_of_the_birth_not_seen_yet():
    c = run(*alive(10), n(DDEATH, 3, 11), n(DDEATH, 2, 10), *alive(11), n(TOPIC, 2, 11))
    assert temp(c) is None


def test_a_death_under_a_missed_birth_ends_with_the_next_one():
    c = run(*alive(10), n(DDEATH, 3, 11), n(TOPIC, 2, 12), *alive(12, v=4.0))
    assert temp(c).value == 4.0


@pytest.mark.parametrize("seq", [2, 3])
def test_a_death_counts_whatever_the_seq_says(seq):
    c = run(*alive(10), n(DDEATH, seq, 10), n(NBIRTH, 0, 11), n(TOPIC, 1, 11))
    assert temp(c) is None and recorded(c) == {"device-dead": 1}
    c.on_message(*n(DBIRTH, 2, 11, v=4.0))
    assert temp(c).value == 4.0


def test_a_repeated_node_birth_brings_no_dead_device_back():
    c = run(*alive(10), n(DDEATH, 2, 10), *alive(10))
    assert temp(c) is None


def test_a_dead_device_does_not_come_back_with_a_birth_of_the_number_it_died_under():
    # the NBIRTH in between is of another stream, so the numbers do not say which one is later
    c = run(*alive(10), n(DDEATH, 3, 1, B), n(NBIRTH, 0, 12), n(DBIRTH, 1, 1, B))
    assert temp(c) is None


def test_numbers_do_not_order_a_stream_that_two_births_have_replaced():
    # Vor remembers the last two births: the death counts, and the device has no value until it is born again
    c = run(*alive(10), *alive(1, B), *alive(2, B), n(DDEATH, 2, 10))
    assert temp(c) is None


def test_without_numbers_too_only_a_new_node_birth_brings_the_device_back():
    c = dead()
    c.on_message(DBIRTH, payload(3, value(3.0)))
    c.on_message(TOPIC, payload(4, value(4.0)))
    assert temp(c) is None and recorded(c) == {"device-dead": 2}
    for step in [(NBIRTH, payload(0)), (DBIRTH, payload(1, value(5.0)))]:
        c.on_message(*step)
    assert temp(c).value == 5.0


def test_a_late_birth_of_the_node_birth_before_brings_no_dead_device_back():
    # without numbers a birth of the earlier session can carry just the seq that is expected
    c = run((NBIRTH, payload(0)), (DBIRTH + "-2", payload(1, value(1.0))), (DBIRTH + "-3", payload(2, value(1.0))),
            (NBIRTH, payload(0)), (DBIRTH, payload(1, value(20.0))), (DDEATH, payload(2)), (DBIRTH, payload(3, value(10.0))))
    assert temp(c) is None


def test_the_numbers_kept_do_not_grow():
    c = SampleCache()
    for i in range(1, 500):
        for step in alive(i):
            c.on_message(*step)
        c.on_message(*n(DDEATH, 2, i))
    assert all(len(v) <= 2 for v in c._numbers.values()) and all(len(v) == 1 for v in c._dead.values())


@pytest.mark.parametrize("before", [[], alive(1, B), [(NBIRTH, payload(0)), (DBIRTH, payload(1, value(1.0)))]])
@pytest.mark.parametrize("deaths", [[11], [11, 12], [12, 11]])
def test_no_birth_up_to_the_one_the_device_died_under_brings_it_back(before, deaths):
    # Codex and Fable: Vor knows no birth of the stream when the deaths arrive, so nothing holds the earlier NBIRTHs back
    c = run(*before, *[n(DDEATH, 3, d) for d in deaths])
    for birth in range(10, max(deaths) + 1):
        for step in [*alive(birth), n(TOPIC, 2, birth)]:
            c.on_message(*step)
            assert temp(c) is None, birth
    for step in alive(max(deaths) + 1, v=4.0):
        c.on_message(*step)
    assert temp(c).value == 4.0
