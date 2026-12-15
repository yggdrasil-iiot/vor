# Q-wire: how Muninn reports a missing or unusable reading (v1)

## Status

- **Version:** 1
- **Accepted:** 2026-12-16
- **Owner:** `muninn` (the producer)
- **Consumers:** `vor`, the `forseti` bridge, the `sparkplug-governance-lab` JSON bridge

Each consumer keeps a copy of this file and records its SHA-256 next to the tests that implement it. Any change to this file is a new version.

## Why

The Yggdrasil implementation plan (work item M1) requires that a failed read or missing metadata reach consumers as an explicit missing value for that key, distinct from a key that is simply absent from a change set.

Today there is no such representation. Muninn also substitutes `StatusCode` `0` (`Good`) when the OPC UA client returns no `StatusCode` object (`OpcUaInstanceBrowser`), and `SampledMember.statusCode` is a primitive `long`, so "no status" cannot be expressed.

## Current wire (v0)

The v0 wire format is already shipped in `SparkplugCodec` and applies to every sample metric in `DBIRTH`, `NDATA`, and `DDATA`:

- **Metric timestamp:** The OPC UA source timestamp, never the send time; omitted when the server returned none. The payload timestamp is the send time.
- **Property `Quality` (`Int32`):** Sparkplug 3.0 well-known property, a lossy projection: `192` (`GOOD`), `0` (`BAD`), `500` (`STALE`). Bad or reserved severity is `BAD`; `Uncertain_LastUsableValue` is `STALE`; `Good` and every other `Uncertain` code is `GOOD`.
- **Property `ua_statuscode` (`UInt32`):** The raw 32-bit `StatusCode`, lossless.
- **Property `ua_server_timestamp` (`UInt64`, epoch ms):** Omitted when the server returned none.

## Rules (v1)

- **W1.** An explicit missing reading is a metric with the member's declared name and declared datatype, `is_null = true`, and no value.
- **W2.** A missing metric carries the property `missing_reason` (`String`). The property appears only on metrics with `is_null = true`.
- **W3.** Nothing is synthesised. `ua_statuscode` appears only when a `StatusCode` was received. `Quality` appears only when `ua_statuscode` does, and is derived from it by the v0 rule. The metric timestamp appears only when a source timestamp was received; `ua_server_timestamp` appears only when a server timestamp was received.
- **W4.** A missing metric keeps whatever raw status and timestamps were received (W3 applies to it unchanged). Example: a `Bad` read with no value carries `is_null = true`, `missing_reason = value-absent`, `ua_statuscode` with the `Bad` code, and its timestamps.
- **W5.** A key absent from an `NDATA` or `DDATA` means "no new reading". A consumer keeps the previous sample with its previous timestamps and never stamps the previous value with a newer time. A metric with `is_null = true` means the previous value for that key must not be used any more.
- **W6.** A missing metric whose name and datatype match the definition is conformant. Egress validation must not drop it.
- **W7.** A member that cannot be read at birth is declared in `DBIRTH` as a missing metric (W1, W2).
- **W8.** This contract does not decide how a consumer judges the reading (for example, which refusal reason `vor` returns, or which state the twin shows). Those verdicts belong to each consumer and to the common quality test data Q of the implementation plan.

## Missing reasons

| value | when |
| --- | --- |
| `read-failed` | The read raised an error or returned no `DataValue`. |
| `read-timeout` | The read did not complete within Muninn's read time limit. |
| `status-absent` | A `DataValue` arrived without a `StatusCode` object. |
| `value-absent` | A `DataValue` arrived with no value (for example, a `Bad` read). |
| `type-mismatch` | A value arrived whose type does not match the declared datatype. |

A consumer treats a `missing_reason` value it does not know as missing (fail closed) and records the raw string.

## Consumers

| consumer | decoder today | what it must add |
| --- | --- | --- |
| `vor` | `src/vor/sparkplug.py` already reads `is_null` (field 7) and returns no value; `src/vor/stream.py` caches samples. | Read `missing_reason`; on an `is_null` metric, drop the cached previous value for that key at once (W5); keep omitted keys' previous timestamps. |
| `forseti` bridge | `SparkplugPayloads.DecodedMetric` already has `isNull`; `BridgeCore.value` returns `null` for it. | Carry `missing_reason` into the record it writes for that member. |
| `sparkplug-governance-lab` JSON bridge | `JsonBridgeCore` writes value `null` when `getIsNull` is `true`. | Write `missing_reason` next to the `null` value; never write a normal value for it. |

## Compatibility

Existing v0 consumers already decode `is_null` and ignore properties they do not know, so a v1 missing metric reaches them as a `null` value without a reason.

A v0 consumer never sees a synthesised `Good` after v1, because W3 stops Muninn from sending `ua_statuscode = 0` for an unknown status. Consumers that required `ua_statuscode` on every metric will now see it absent on `status-absent` metrics; `vor` already refuses such a sample as `sample-unknown`.

## Contract tests

By organization rule, there is no shared code between producer and consumers.

Muninn's tests encode one payload per row of the missing-reasons table, plus one normal metric and one `Bad`-with-value metric, and assert that the bytes follow W1-W4 and W7.

Each consumer writes its own test that builds the same cases from this file and checks its decoding, including:

- the W5 sequence `normal -> missing -> normal` for one key;
- an `NDATA` that omits the key (previous timestamp kept, refused once older than the policy's maximum age).

## Follow-up changes

One PR each; these changes are not part of this document:

- **`muninn`:** `SampledMember` gains a nullable status code and a missing reason; `OpcUaInstanceBrowser` stops substituting `0` and records the reason; `SparkplugCodec` writes W1-W4; `EgressValidator` follows W6; `EdgeSession` births follow W7.
- **`vor`, `forseti`, `sparkplug-governance-lab`:** The consumer changes in the table above, each with its contract test.
