"""Keeps the latest Sparkplug B sample of every metric Muninn publishes, and nothing older.

A sample is cached only inside a session Vor saw begin: an NBIRTH (seq 0) opens it and every later message of that
edge node must carry the next seq (0-255, wrapping). A gap, an NDEATH or a DDEATH drops the cached samples, and data
that arrives outside an open session is not cached, so a reader started mid-session reports no sample until the next
birth. Each sample replaces the previous one whole: metadata is never carried over from an earlier message.

Samples are keyed by group, edge, device and metric, so two devices of one edge that publish the same metric name
keep a sample each; node-level data (NBIRTH, NDATA) has no device.

Muninn's Q-wire contract v1 (docs/contracts/upstream/q-wire.md): a metric with is_null set is an explicit missing
reading. It replaces the cached sample of its key at once, so the previous value is never used again, and the
sample keeps whatever status and timestamps came with it plus the raw `missing_reason` string. A key absent from a
data message is no new reading: its cached sample stays as it was, previous timestamps included, and ages out
under the policy like any other sample. Missing readings are counted by their raw reason.

Q-wire v2 (docs/contracts/upstream/q-wire-v2.md): a DDATA may carry a sample number, and may be the replay of an earlier
sample (is_historical). A replayed message, and one whose v2 fields are malformed, still takes its place in the seq
check but is never cached, so it neither replaces, clears nor refreshes a current value (W22, W24). An NDEATH that
names another bdSeq than the open session is the late Will of an earlier connection and ends nothing, unless Vor
itself was disconnected since that session's birth: it may then have missed a newer birth, and any NDEATH ends it.

Q-wire event v2 (draft, docs/contracts/upstream/q-wire-event-v2.md): a device whose DBIRTH carries `record_kind` sends
joining results, which are events and never current values. Nothing of such a device is cached, its DBIRTH included,
until a later birth says otherwise; its messages only take their place in the seq check (E19). A malformed message,
and one of a kind this reader does not know, is counted in `unused_messages` and logged the first time.

Q-wire v3 (docs/contracts/upstream/q-wire-v3.md): a metric that carries `timestamp_origin` has the time of Muninn's read
instead of a source timestamp. It is cached without a source timestamp, so no policy takes it for a fresh reading (W28).

Q-wire session (docs/contracts/upstream/q-wire-session.md): after a DDEATH the data of that device takes its place in
the seq check but is not used until the device's own DBIRTH (SB19) under a later NBIRTH (SB12). The birth number is not
required (SB18). Where a message has one, it says first which birth the message belongs to (SB24): one of an earlier birth
is counted and otherwise ignored, its seq too, and one of a birth whose NBIRTH has not arrived closes the session.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlparse

from . import qwire, sparkplug

NAMESPACE = "spBv1.0"
QUALITY, UA_STATUSCODE, UA_SERVER_TIMESTAMP = "Quality", "ua_statuscode", "ua_server_timestamp"
MISSING_REASON = "missing_reason"
BD_SEQ, GOVERNED_DEFINITION = "bdSeq", "governed_definition"
# The missing-reasons table of Q-wire v1, and the two of v3 (W32). Any other value is still a missing reading (fail closed).
MISSING_REASONS = ("read-failed", "read-timeout", "status-absent", "value-absent", "type-mismatch",
                   "member-absent", "duplicate-name")

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Sample:
    topic: str
    device: str | None
    metric: str
    datatype: int | None
    value: object
    quality: int | None
    status_code: int | None
    source_timestamp: int | None
    server_timestamp: int | None
    received_at: int
    seq: int | None
    missing: bool = False
    # The raw missing_reason string as received; None when a missing metric carried none.
    missing_reason: str | None = None


@dataclass(frozen=True)
class UnusedMessage:
    """The device whose message was not used, the verdict (malformed, not-understood, device-dead or earlier-birth) and why."""
    group: str
    edge: str
    device: str | None
    verdict: str
    reason: str


def _missing_reason(props: dict) -> str | None:
    raw = props.get(MISSING_REASON)
    return raw if raw is None or isinstance(raw, str) else repr(raw)


def _birth_metric(payload: sparkplug.Payload, name: str):
    return next((m.value for m in payload.metrics if m.name == name), None)


class SampleCache:
    def __init__(self, clock_ms=lambda: time.time_ns() // 1_000_000):
        self._clock_ms = clock_ms
        self._lock = threading.Lock()
        self._next_seq: dict[tuple[str, str], int] = {}
        self._bd_seq: dict[tuple[str, str], object] = {}
        self._samples: dict[tuple[str, str, str | None, str], Sample] = {}
        self._missing_counts: dict[str | None, int] = {}
        self._definitions: dict[tuple[str, str], qwire.Definition | None] = {}
        self._joining: dict[tuple[str, str], set[str | None]] = {}
        self._unused: dict[UnusedMessage, int] = {}
        self._birth_count: dict[tuple[str, str], int] = {}   # accepted NBIRTHs, a repeated one counted once
        # The birth numbers of the last accepted NBIRTH and of the one before it; None for an NBIRTH without one.
        self._numbers: dict[tuple[str, str], tuple[tuple[str, int] | None, tuple[str, int] | None]] = {}
        self._missed: dict[tuple[str, str], tuple[str, int]] = {}   # the largest number seen of a birth whose NBIRTH has not arrived
        # Dead devices: `_birth_count` at the death, and the number of the birth they died under.
        self._dead: dict[tuple[str, str], dict[str, tuple[int, tuple[str, int] | None]]] = {}
        self._timestamp_faults: dict[tuple[str, str, str | None, str, str], int] = {}

    def unused_messages(self) -> dict[UnusedMessage, int]:
        """Messages not used since start, by device, verdict and reason, with how often each kind arrived."""
        with self._lock:
            return dict(self._unused)

    def _record_unused(self, group: str, edge: str, device: str | None, why: qwire.Unused) -> None:
        key = UnusedMessage(group, edge, device, why.verdict, why.reason)
        self._unused[key] = self._unused.get(key, 0) + 1
        if self._unused[key] == 1:
            log.warning("%s message of %r/%r/%r not used: %s", why.verdict, group, edge, device, why.reason)

    def timestamp_faults(self) -> dict[tuple[str, str, str | None, str, str], int]:
        """Metrics with a broken `timestamp_origin` since start, by (group, edge, device, metric, what was wrong)."""
        with self._lock:
            return dict(self._timestamp_faults)

    def _record_timestamp_fault(self, group: str, edge: str, device: str | None, metric: str, why: str) -> None:
        key = (group, edge, device, metric, why)
        self._timestamp_faults[key] = self._timestamp_faults.get(key, 0) + 1
        if self._timestamp_faults[key] == 1:
            log.warning("timestamp_origin of %r/%r/%r/%r: %s; read as no source timestamp", *key)

    def missing_counts(self) -> dict[str | None, int]:
        """Missing readings cached since start, by raw missing_reason (None: the metric carried no reason)."""
        with self._lock:
            return dict(self._missing_counts)

    def get(self, group: str, edge: str, device: str | None, metric: str) -> Sample | None:
        with self._lock:
            return self._samples.get((group, edge, device, metric))

    def elsewhere(self, group: str, edge: str, device: str | None, metric: str) -> Sample | None:
        """The most recently received sample of the metric on the edge under any device other than this one."""
        with self._lock:
            others = [s for k, s in self._samples.items()
                      if k[0] == group and k[1] == edge and k[2] != device and k[3] == metric]
        return max(others, key=lambda s: s.received_at, default=None)

    def _drop(self, group: str, edge: str, device: str | None = None) -> None:
        for key in [k for k in self._samples
                    if k[0] == group and k[1] == edge and (device is None or k[2] == device)]:
            del self._samples[key]

    def _earlier(self, node: tuple[str, str], number: tuple[str, int] | None) -> bool:
        """Whether the number names a birth before the last accepted one (SB24 b). Two streams have no order."""
        current, previous = self._numbers.get(node, (None, None))
        if number is None or number == current:
            return False
        return number == previous or any(n is not None and n[0] == number[0] and number[1] < n[1] for n in (current, previous))

    def _not_seen_yet(self, node: tuple[str, str], number: tuple[str, int] | None) -> bool:
        """Whether the number names a birth after the last accepted one, in its stream (SB24 c)."""
        current = self._numbers.get(node, (None, None))[0]
        return number is not None and current is not None and number[0] == current[0] and number[1] > current[1]

    def _died(self, node: tuple[str, str], device: str, number: tuple[str, int] | None) -> None:
        """Remembers a death, and of two the number that can still matter: that of a birth whose NBIRTH has not arrived."""
        dead, held = self._dead.setdefault(node, {}), None
        if device in dead:
            held = dead[device][1]
        if held is not None and (number is None or number == self._numbers.get(node, (None, None))[0]
                                 or (number[0] == held[0] and number[1] < held[1])):
            number = held
        dead[device] = (self._birth_count.get(node, 0), number)

    def _comes_back(self, node: tuple[str, str], device: str | None, number: tuple[str, int] | None) -> bool:
        """Whether a DBIRTH brings a dead device back: under an NBIRTH after the death, and not of the birth the device died under
        or of an earlier one of its stream (SB12, SB24 c). An edge without birth numbers may send the DBIRTH alone: the session is
        open, so its seq shows that it came after the death. One death is held: of two streams the later message counts."""
        births, died_under = self._dead[node][device]
        current = self._numbers.get(node, (None, None))[0]
        return (self._birth_count.get(node, 0) > births or current is None) and not any(
            n is not None and died_under is not None and n[0] == died_under[0] and n[1] <= died_under[1] for n in (current, number))

    def connected(self) -> None:
        """A new broker connection: births may have been missed, so no NDEATH can be told apart as a late one."""
        with self._lock:
            self._bd_seq.clear()

    def on_message(self, topic: str, data: bytes) -> None:
        received_at = self._clock_ms()
        parts = topic.split("/")
        if len(parts) < 4 or parts[0] != NAMESPACE:
            return
        group, kind, edge = parts[1], parts[2], parts[3]
        device = parts[4] if len(parts) > 4 else None
        try:
            payload = sparkplug.decode(data)
        except sparkplug.DecodeError:
            with self._lock:
                self._next_seq.pop((group, edge), None)
                self._drop(group, edge)
            return
        node = (group, edge)
        number = qwire.birth_number(payload.metrics)
        with self._lock:
            if kind == "NDEATH":
                born, died = self._bd_seq.get(node), _birth_metric(payload, BD_SEQ)
                if node in self._next_seq and born is not None and died is not None and died != born:
                    return
                self._next_seq.pop(node, None)
                self._drop(group, edge)
                return
            if kind not in ("NBIRTH", "NDATA", "DBIRTH", "DDATA", "DDEATH"):
                return
            origins = [qwire.source_timestamp(m) for m in payload.metrics]
            if kind in ("NDATA", "DBIRTH", "DDATA"):
                for m, (_, fault) in zip(payload.metrics, origins):   # recorded whether or not the message is used (W28)
                    if fault:
                        self._record_timestamp_fault(group, edge, device, m.name, fault)
            missed = self._missed.get(node)
            if self._earlier(node, number) or (kind == "NBIRTH" and missed and number and number[0] == missed[0] and number[1] < missed[1]):
                self._record_unused(group, edge, device, qwire.Unused(qwire.EARLIER_BIRTH, f"{kind} of an earlier birth"))
                return
            if kind == "NBIRTH":
                self._drop(group, edge)
                current, previous = self._numbers.get(node, (None, None))
                if number is None or number != current:
                    self._birth_count[node] = self._birth_count.get(node, 0) + 1
                    self._numbers[node] = (number, current)
                self._missed.pop(node, None)
                self._bd_seq[node] = _birth_metric(payload, BD_SEQ)
                self._definitions[node] = qwire.definition(_birth_metric(payload, GOVERNED_DEFINITION))
                self._joining[node] = set()
                if payload.seq == 0:
                    self._next_seq[node] = 1
                else:
                    self._next_seq.pop(node, None)
                return
            if kind == "DDEATH" and device is not None:   # at once, whatever the seq says, also in a closed session (SB19)
                self._died(node, device, number)
                self._drop(group, edge, device)
            if self._not_seen_yet(node, number):
                self._missed[node] = max(number, missed) if missed else number
                self._next_seq.pop(node, None)
                self._drop(group, edge)
                return
            expected = self._next_seq.get(node)
            if expected is None:
                return
            if payload.seq != expected:
                self._next_seq.pop(node, None)
                self._drop(group, edge)
                return
            self._next_seq[node] = (expected + 1) % 256
            if kind == "DDEATH":
                if device is None:
                    self._drop(group, edge)
                return
            if device in self._dead.get(node, {}):
                if kind == "DBIRTH" and self._comes_back(node, device, number):
                    del self._dead[node][device]
                else:
                    self._record_unused(group, edge, device, qwire.Unused(qwire.DEVICE_DEAD, "sent by a device after its DDEATH, or before it and late"))
                    return
            joining = self._joining[node]
            if any(qwire.RECORD_KIND in m.properties for m in payload.metrics):
                joining.add(device)
                self._drop(group, edge, device)
            elif kind == "DBIRTH":
                joining.discard(device)
            if device in joining or (kind == "DDATA" and qwire.is_v2(payload.metrics)):
                judge = qwire.joining if device in joining else qwire.numbered
                why = judge(payload.metrics, self._definitions[node]) if kind == "DDATA" else None
                if why:
                    self._record_unused(group, edge, device, why)
                if why or device in joining or payload.metrics[0].is_historical:
                    return
            for m, (source, _) in zip(payload.metrics, origins):
                if m.name is None:
                    continue
                props = m.properties
                # A missing_reason on a metric that is not null breaks W2; it is read as missing (fail closed).
                missing = m.is_null or MISSING_REASON in props
                reason = _missing_reason(props) if missing else None
                if missing:
                    self._missing_counts[reason] = self._missing_counts.get(reason, 0) + 1
                self._samples[(group, edge, device, m.name)] = Sample(
                    topic=topic, device=device, metric=m.name, datatype=m.datatype,
                    value=None if missing else m.value,
                    quality=props.get(QUALITY), status_code=props.get(UA_STATUSCODE),
                    source_timestamp=source, server_timestamp=props.get(UA_SERVER_TIMESTAMP),
                    received_at=received_at, seq=payload.seq, missing=missing, missing_reason=reason)


class MqttFeed:
    """Subscribes to every Sparkplug B topic on the broker and feeds the cache. Read-only: it publishes nothing."""

    def __init__(self, url: str, cache: SampleCache, client_id: str = "vor-reader"):
        import paho.mqtt.client as mqtt

        u = urlparse(url)
        self.host, self.port = u.hostname or "localhost", u.port or 1883
        self.cache = cache
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id, clean_session=True)
        self.client.on_connect = self._on_connect
        self.client.on_message = lambda _c, _u, msg: cache.on_message(msg.topic, msg.payload)
        self.subscribed = threading.Event()
        self.client.on_subscribe = lambda *_: self.subscribed.set()

    def _on_connect(self, client, _userdata, _flags, reason_code, _properties):
        if not reason_code.is_failure:
            self.cache.connected()
            client.subscribe(f"{NAMESPACE}/#", qos=1)

    def start(self) -> None:
        self.client.connect_async(self.host, self.port)
        self.client.loop_start()

    def stop(self) -> None:
        self.client.loop_stop()
        self.client.disconnect()
