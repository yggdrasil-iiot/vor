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

Q-wire v2 (draft, Muninn's q-wire-v2.md): a DDATA may carry a sample number, and may be the replay of an earlier
sample (is_historical). A replayed message, and one whose v2 fields are malformed, still takes its place in the seq
check but is never cached, so it neither replaces, clears nor refreshes a current value (W22, W24). An NDEATH that
names another bdSeq than the open session is the late Will of an earlier connection and ends nothing, unless Vor
itself was disconnected since that session's birth: it may then have missed a newer birth, and any NDEATH ends it.
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlparse

from . import sparkplug

NAMESPACE = "spBv1.0"
QUALITY, UA_STATUSCODE, UA_SERVER_TIMESTAMP = "Quality", "ua_statuscode", "ua_server_timestamp"
MISSING_REASON = "missing_reason"
BD_SEQ = "bdSeq"
SAMPLE_STREAM, SAMPLE_SEQ, DEFINITION_SHA256 = "sample_stream", "sample_seq", "definition_sha256"
SAMPLED_AT = "sampled_at"
MAX_SAMPLE_SEQ = 2**53 - 1
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# The missing-reasons table of Q-wire v1. Any other value is still a missing reading (fail closed).
MISSING_REASONS = ("read-failed", "read-timeout", "status-absent", "value-absent", "type-mismatch")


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


def _missing_reason(props: dict) -> str | None:
    raw = props.get(MISSING_REASON)
    return raw if raw is None or isinstance(raw, str) else repr(raw)


def _birth_metric(payload: sparkplug.Payload, name: str):
    return next((m.value for m in payload.metrics if m.name == name), None)


def _is_current(payload: sparkplug.Payload) -> bool:
    """Whether the metrics of a DDATA are current values: a v1 message, or a well-formed live v2 message (W22)."""
    metrics = payload.metrics
    fields = (SAMPLE_STREAM, SAMPLE_SEQ, DEFINITION_SHA256, SAMPLED_AT)
    if not any(m.is_historical or any(f in m.properties for f in fields) for m in metrics):
        return True
    if any(m.is_historical for m in metrics):
        return False
    first = metrics[0].properties
    stream, number = first.get(SAMPLE_STREAM), first.get(SAMPLE_SEQ)
    return (isinstance(stream, str) and _UUID.fullmatch(stream) is not None
            and isinstance(number, int) and 0 <= number <= MAX_SAMPLE_SEQ
            and all(m.property_types.get(SAMPLE_STREAM) == sparkplug.STRING
                    and m.property_types.get(SAMPLE_SEQ) == sparkplug.INT64 for m in metrics)
            and all(m.properties.get(SAMPLE_STREAM) == stream and m.properties.get(SAMPLE_SEQ) == number
                    for m in metrics))


class SampleCache:
    def __init__(self, clock_ms=lambda: time.time_ns() // 1_000_000):
        self._clock_ms = clock_ms
        self._lock = threading.Lock()
        self._next_seq: dict[tuple[str, str], int] = {}
        self._bd_seq: dict[tuple[str, str], object] = {}
        self._samples: dict[tuple[str, str, str | None, str], Sample] = {}
        self._missing_counts: dict[str | None, int] = {}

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
        with self._lock:
            if kind == "NDEATH":
                born, died = self._bd_seq.get(node), _birth_metric(payload, BD_SEQ)
                if node in self._next_seq and born is not None and died is not None and died != born:
                    return
                self._next_seq.pop(node, None)
                self._drop(group, edge)
                return
            if kind == "NBIRTH":
                self._drop(group, edge)
                self._bd_seq[node] = _birth_metric(payload, BD_SEQ)
                if payload.seq == 0:
                    self._next_seq[node] = 1
                else:
                    self._next_seq.pop(node, None)
                return
            if kind not in ("NDATA", "DBIRTH", "DDATA", "DDEATH"):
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
                self._drop(group, edge, device)
                return
            if kind == "DDATA" and not _is_current(payload):
                return
            for m in payload.metrics:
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
                    source_timestamp=m.timestamp, server_timestamp=props.get(UA_SERVER_TIMESTAMP),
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
