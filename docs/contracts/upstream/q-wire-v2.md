# Q-wire v2: sample numbers and replayed samples

## Status

- Version: 2
- Accepted: 2026-12-25. Implemented and merged in `yggdrasil-iiot/muninn#20`, `yggdrasil-iiot/vor#31` and `yggdrasil-iiot/forseti#65`. Two consumer behaviours differ from the rules; see "Known deviations".
- Change rule: a change to a field or a rule of this file is a new version.
- Owner: `muninn` (the producer)
- Consumers: `vor`, the `forseti` bridge, the `sparkplug-governance-lab` JSON bridge
- Base: `q-wire.md` (v1) stays in force unchanged, W1 to W8 included. This file only adds rules. Consumers pin the SHA-256 of `q-wire.md`, so v1 is not edited.

## Why

- Sparkplug `seq` wraps at 256 and restarts at 0 at every `NBIRTH`. It cannot show how many samples were lost across a disconnection. A loss of an exact multiple of 256 messages is invisible.
- With `--store`, Muninn keeps the samples it reads while disconnected and sends them later. A consumer needs to tell such a sample from a live one, know which sample it is, and know which definition it was read under.

## Scope

- v2 is on only when Muninn runs with `--reconnect`. Without it, the wire follows v1 and has none of the fields below.
- v2 applies to `DDATA` only. `--reconnect` therefore needs a device (`--hierarchy`). `NDATA` stays v1.
- Not in this contract: confirmation that a consumer stored a sample (`store-confirmation.md`), how long Muninn keeps samples, when it replays them, and how a consumer judges completeness. Adding a confirmation channel later does not change the fields below.

## Fields

| field | where | type | presence | meaning |
| --- | --- | --- | --- | --- |
| `sample_stream` | metric property | `String` | every metric of a v2 `DDATA` | Identifies one run of the Muninn process. A random UUID, lowercase, 36 characters. |
| `sample_seq` | metric property | `Int64` | every metric of a v2 `DDATA` | Number of the record in its stream. 0 to 2^53 - 1. Never wraps. |
| `is_historical` | Sparkplug metric field | boolean | `true` on every metric of a replayed message, otherwise absent or `false` | The message is a replay, not the current value. |
| `definition_sha256` | metric property | `String` | every metric of a replayed message only | SHA-256 of the exact `governed_definition` bytes the sample was read under, 64 lowercase hex characters. |
| `sampled_at` | metric property | `UInt64`, epoch ms | optional | Muninn's clock when it started the read. Diagnostic only; no consumer rule depends on it. |

## Rules (v2)

### Numbering

- **W9.** A record is the result of one read cycle of one device. Muninn starts a new `sample_stream` at every process start, numbers its first record 0, and adds 1 for each record it creates. A cycle whose members all came back missing is a record and takes a number. A cycle that did not run, or that has no conformant member to send, creates no record and takes no number.
- **W10.** The identity of a record is (group, edge, device, `sample_stream`, `sample_seq`). A number is never used again for another record, also after a restart or a failed write to disk.
- **W11.** The content of a record never changes. Metric names, datatypes, values, `is_null`, `missing_reason`, `ua_statuscode`, `Quality`, metric timestamps, and `ua_server_timestamp` are the same each time it is sent. The payload timestamp, `seq`, `is_historical`, and `definition_sha256` are not part of the content.
- **W12.** One record is one `DDATA`, and one `DDATA` carries one record. It is never split and never merged.
- **W13.** `DBIRTH` carries no sample number. Its values are a separate read that declares the current state.

### Replay

- **W14.** A record may be sent more than once, live, replayed, or both. A replayed message keeps the record's original stream and number.
- **W15.** A replayed message takes the next `seq` of the current session like any other message. It is sent only after that session's births.
- **W16.** Muninn sends a record only when the definition it was read under has the same SHA-256 as the `governed_definition` of the current `NBIRTH` and the device is the same. Any other record is not sent, and its number stays missing on the wire.
- **W17.** Live and replayed messages of one stream may be interleaved. One pass of a replay sends the messages of a stream in ascending number order; a later pass or a repeat may go back to lower numbers. Consumers do not rely on the arrival order across live and replayed messages.

### What a consumer may conclude

- **W18.** Two received records with consecutive numbers in one stream prove that no record between them was lost. They do not prove that the plant was observed between them, because a cycle that did not run takes no number. A consumer checks the source timestamps for that.
- **W19.** A missing number between two received numbers of a stream is a lost record as far as the consumer knows. It may still arrive. Muninn does not announce which numbers will never arrive.
- **W20.** Nothing is proved across two streams. A restart that lost nothing looks the same as a restart that lost records. The first number of a stream is 0, so records missing at the start of a stream are visible once a later one arrives. Records missing at the end of a stream are not visible from the numbers.
- **W21.** A message that a consumer refuses only because it has no usable timestamp still counts for the continuity of the numbers. A record the consumer refuses for being too old, or that conflicts with another one, is not evidence.

### Malformed messages

- **W22.** A `DDATA` in which any metric carries a v2 field is a v2 message. It is malformed when `sample_stream` or `sample_seq` is absent from a metric, differs between metrics, has another type, or is out of range; when `is_historical` differs between metrics; or when `is_historical` is `true` and `definition_sha256` is absent, differs between metrics, or is not the SHA-256 of the current session's `governed_definition`. A consumer uses no value of a malformed message and records it as refused. It still counts its `seq`.
- **W23.** Two messages with the same record identity and different content are a conflict. Neither is evidence for that number.
- **W24.** W5 applies to live messages only. A replayed value or a replayed missing metric never changes, clears, or refreshes the current value of its key.

## Consumers

| consumer | what v2 requires of it | state |
| --- | --- | --- |
| `vor` | Check `seq` of a replayed message and do not cache it (W24). Ignore an `NDEATH` whose `bdSeq` is not that of the current session, because a reconnecting edge can have the Will of its old connection arrive after the new birth. | Merged. After Vor itself was disconnected, any `NDEATH` ends the session until the next birth, because Vor may have missed a newer birth. It keeps no record of a malformed message (see "Known deviations"). |
| `forseti` bridge | Refuse malformed messages (W22). Carry `sample_stream`, `sample_seq`, and `is_historical` into the record it writes. Do not use the time of a replayed message as the last event time or as a bound of a `seq-gap`. A `seq-gap` followed by a replayed message waits for the next live message with a time. | Merged. |
| `sparkplug-governance-lab` JSON bridge | Skip metrics with `is_historical = true`. Its published fields do not change. | Did so before v2. |

`forseti` also has a rule that uses the numbers to give replayed samples back to a visit (S12); that rule belongs to `forseti` and is not part of this contract.

## Rollout order

1. Deploy versions of `vor` and the `forseti` bridge that implement this file.
2. Turn v2 on in Muninn.

A v1 consumer ignores properties it does not know, but one that also ignores `is_historical` takes a replayed value for the current value. Replay stays off until every consumer of current values on that broker honours W24.

## Contract tests

Producer and consumers share no code. Each side builds its own payloads from this file.

| case | expected |
| --- | --- |
| live record | stream and number on every metric, no `is_historical`, no `definition_sha256` |
| all members missing | a number is taken; every metric is `is_null` with a `missing_reason` |
| cycle that did not run | the next record has the next number |
| the same record live and then replayed | same identity and content; the replay adds `is_historical` and `definition_sha256` |
| restart | new stream, first number 0; stored records of the old stream keep their stream and numbers |
| number above 2^53 - 1, negative, or of another type | malformed |
| one metric without `sample_seq`, or with another one | malformed |
| `is_historical` on some metrics only | malformed |
| replay with the hash of another definition | malformed for the consumer; never sent by Muninn |
| same identity, different content | conflict |
| replayed value or replayed missing metric for a key with a current value | the current value is unchanged |
| v2 off | output equal to the v1 encoding of the same samples and timestamps |

## Known deviations

The rules above stay as written, but the merged consumers differ from them in two places.

- W22: `vor` uses no value of a malformed message and still counts its `seq`, but it does not record the message as refused.
- W23: the Forseti engine voids a number when its messages claim different times or when every sample is in conflict. When only some samples conflict and the times agree, it drops those samples and still counts the number as delivered. W23 says that neither message is evidence for the number.

## Difference from Sparkplug 3.0

Sparkplug 3.0 requires a timestamp on every metric of an `NBIRTH`, a `DBIRTH`, an `NDATA`, and a `DDATA` (`tck-id-payloads-name-birth-data-requirement`). Muninn does not always send one. A member has no timestamp when the server gives no source timestamp, because W3 of `q-wire.md` does not allow a made-up time. This was found on 2026-12-25 and is not corrected. A correction changes a rule and requires a new version.

## Limits

- The properties make messages larger. A Tahu 1.0.14 encoding of 20 `Double` metrics is 2,059 bytes in v1, 3,739 bytes live in v2 and 5,559 bytes replayed in v2, with the largest `sample_seq`. One Forseti bridge took 2,000 live messages of 20 `Double` metrics per second on a development PC (`../design/2026-12-24-reconnect-store-forward.md`). No field network was measured.
