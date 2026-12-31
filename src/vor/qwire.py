"""Judges a whole DDATA by the message rules of Muninn's contracts, which are copied under docs/contracts/upstream.

`numbered` is rule W22 of Q-wire v2: the sample number, the replay flag and the definition hash. `joining` is E30 to
E32 of Q-wire event v2 (a draft): one record of a joining device, which is a result or an entry about the intake.
Neither says anything about a value; both only say whether the message is one the contract describes.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

from . import sparkplug
from .sparkplug import BOOLEAN, DATETIME, DOUBLE, FLOAT, INT8, INT16, INT32, INT64, STRING, UINT8, UINT16, UINT32, UINT64

SAMPLE_STREAM, SAMPLE_SEQ, DEFINITION_SHA256 = "sample_stream", "sample_seq", "definition_sha256"
SAMPLED_AT = "sampled_at"
RECORD_KIND = "record_kind"
MAX_SAMPLE_SEQ = 2**53 - 1
MALFORMED, NOT_UNDERSTOOD, DEVICE_DEAD, EARLIER_BIRTH = "malformed", "not-understood", "device-dead", "earlier-birth"
BIRTH_STREAM, BIRTH_SEQ = "birth_stream", "birth_seq"
TIMESTAMP_ORIGIN, READ_START = "timestamp_origin", "muninn-read-start"
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_TYPES = {"Int8": INT8, "Int16": INT16, "Int32": INT32, "Int64": INT64, "UInt8": UINT8, "UInt16": UINT16,
          "UInt32": UINT32, "UInt64": UINT64, "Float": FLOAT, "Double": DOUBLE, "Boolean": BOOLEAN, "String": STRING,
          "DateTime": DATETIME}
ENTRY, CONFIG_SHA256, REASON = "Intake/Entry", "Intake/ConfigSha256", "Intake/Reason"
# The intake table of the contract: the metrics each entry carries, with their types.
_ENTRIES = {
    "opened": {ENTRY: STRING, CONFIG_SHA256: STRING},
    "idle": {ENTRY: STRING},
    "lost": {ENTRY: STRING, REASON: STRING},
    "rejected": {ENTRY: STRING, REASON: STRING, "Intake/EventTime": INT64, "Intake/ResultId": STRING,
                 "Intake/SequenceNumber": STRING},
}
_MAY_BE_MISSING = {"Intake/EventTime", "Intake/ResultId", "Intake/SequenceNumber"}


@dataclass(frozen=True)
class Unused:
    """Why a message was not used: MALFORMED, NOT_UNDERSTOOD, DEVICE_DEAD or EARLIER_BIRTH, and what was wrong with it."""
    verdict: str
    reason: str


@dataclass(frozen=True)
class Definition:
    """The governed definition an NBIRTH published: the hash of its bytes, and its members with their datatypes."""
    sha256: str
    members: dict[str, int | None] | None   # None when the bytes are not a definition this reader can read


def definition(raw: object) -> Definition | None:
    if not isinstance(raw, bytes):
        return None
    try:
        members = {m["name"]: _TYPES.get(m["type"]) for m in json.loads(raw)["members"]}
    except (ValueError, KeyError, TypeError, RecursionError):
        members = None
    return Definition(hashlib.sha256(raw).hexdigest(), members or None)


def _common(metrics: list[sparkplug.Metric], name: str, datatype: int):
    """The value of a property that every metric carries with this datatype and the same value, else None."""
    first = metrics[0].properties.get(name)
    same = all(m.property_types.get(name) == datatype and m.properties.get(name) == first for m in metrics)
    return first if same else None


def birth_number(metrics: list[sparkplug.Metric]) -> tuple[str, int] | None:
    """The birth number of a message (Q-wire session, SB13): stream and seq from metric 0. None without one or with a faulty one."""
    keys = (BIRTH_STREAM, BIRTH_SEQ)
    if not metrics or any(k in m.properties for m in metrics[1:] for k in keys):
        return None
    m = metrics[0]
    stream, seq = m.properties.get(BIRTH_STREAM), m.properties.get(BIRTH_SEQ)
    if any(k in m.repeated_properties for k in keys) or stream is None or seq is None:
        return None
    if m.property_types[BIRTH_STREAM] != STRING or m.property_types[BIRTH_SEQ] != INT64:
        return None
    if not isinstance(stream, str) or _UUID.fullmatch(stream) is None or not isinstance(seq, int) or not 1 <= seq <= MAX_SAMPLE_SEQ:
        return None
    return stream, seq


def source_timestamp(m: sparkplug.Metric) -> tuple[int | None, str | None]:
    """The OPC UA source timestamp of a metric, and what is wrong with its `timestamp_origin`, if anything (Q-wire v3, W28).

    The key alone decides: a metric that carries it has no source timestamp, whatever the value of the property says."""
    if TIMESTAMP_ORIGIN not in m.properties:
        return m.timestamp, None
    if TIMESTAMP_ORIGIN in m.repeated_properties:
        return None, "repeated"
    if m.property_types[TIMESTAMP_ORIGIN] != STRING or m.properties[TIMESTAMP_ORIGIN] != READ_START:
        return None, "unknown value"
    return None, "no timestamp" if m.timestamp is None else None


def is_v2(metrics: list[sparkplug.Metric]) -> bool:
    fields = (SAMPLE_STREAM, SAMPLE_SEQ, DEFINITION_SHA256, SAMPLED_AT)
    return any(m.is_historical or any(f in m.properties for f in fields) for m in metrics)


def numbered(metrics: list[sparkplug.Metric], current: Definition | None) -> Unused | None:
    """None when a v2 message keeps W22."""
    stream, number = _common(metrics, SAMPLE_STREAM, STRING), _common(metrics, SAMPLE_SEQ, INT64)
    if stream is None or _UUID.fullmatch(stream) is None:
        return Unused(MALFORMED, SAMPLE_STREAM)
    if number is None or not 0 <= number <= MAX_SAMPLE_SEQ:
        return Unused(MALFORMED, SAMPLE_SEQ)
    if len({m.is_historical for m in metrics}) != 1:
        return Unused(MALFORMED, "is_historical")
    if metrics[0].is_historical:
        sha = _common(metrics, DEFINITION_SHA256, STRING)
        if sha is None or current is None or sha != current.sha256:
            return Unused(MALFORMED, DEFINITION_SHA256)
    return None


def joining(metrics: list[sparkplug.Metric], current: Definition | None) -> Unused | None:
    """None when a DDATA of a joining device is a record the contract describes."""
    if not metrics:
        return Unused(MALFORMED, "no metric")
    broken = numbered(metrics, current)
    if broken:
        return broken
    kind = _common(metrics, RECORD_KIND, STRING)
    if kind is None or kind == "declaration":
        return Unused(MALFORMED, RECORD_KIND)
    if metrics[0].timestamp is None or len({m.timestamp for m in metrics}) != 1:
        return Unused(MALFORMED, "timestamp")
    by_name = {m.name: m for m in metrics}
    if len(by_name) != len(metrics) or None in by_name:
        return Unused(MALFORMED, "metric names")
    if kind == "joining-result":
        expected = current.members if current else None
        may_be_missing = expected or {}
    elif kind == "intake-coverage":
        entry = by_name.get(ENTRY)
        if entry is None or entry.datatype != STRING or entry.value is None:
            return Unused(MALFORMED, ENTRY)
        expected, may_be_missing = _ENTRIES.get(entry.value), _MAY_BE_MISSING
        if expected is None:
            return Unused(NOT_UNDERSTOOD, ENTRY)
    else:
        return Unused(NOT_UNDERSTOOD, RECORD_KIND)
    if expected is None or by_name.keys() != expected.keys():
        return Unused(MALFORMED, "metrics of the record")
    for name, m in by_name.items():
        # The decoder leaves the value None when the metric is null, and also when it holds no value of its datatype.
        if m.datatype != expected[name] or (m.value is None and not (m.is_null and name in may_be_missing)):
            return Unused(MALFORMED, "type or value of a metric")
    if CONFIG_SHA256 in by_name and _SHA256.fullmatch(by_name[CONFIG_SHA256].value) is None:
        return Unused(MALFORMED, CONFIG_SHA256)
    return None
