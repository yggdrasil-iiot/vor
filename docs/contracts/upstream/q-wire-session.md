# Q-wire session: a number for every birth

## Status

This file is version 1 of the wire contract between Muninn, an MQTT Sparkplug B 3.0 edge node that reads OPC UA, and its consumers. The owner approved this draft on 2026-12-31 as the basis for implementation. It is not implemented. It counts as accepted when the open items at the end of this file are closed.

The owner is `muninn`. The consumers are the `sparkplug-governance-lab` JSON bridge, `vor`, and the `forseti` bridge.

This file applies together with `q-wire-v3.md` and `q-wire-event-v2.md`. Both files refer to this file. This file changes W9 of `q-wire-v2.md` only as SB10 says.

Change rule: after acceptance, a change to a field or a rule is a new version.

## Why

MQTT keeps the order of messages only within one connection, one topic, and one QoS. After a reconnect, a restart, or a Rebirth, messages of two births can arrive mixed.

Sparkplug gives `seq` and `bdSeq`. `seq` runs from 0 to 255 and wraps. `bdSeq` runs from 0 to 255 and wraps. `bdSeq` appears only in the `NBIRTH` and the `NDEATH`, and it stays the same across a Rebirth. A `DATA` message does not say which `NBIRTH` it belongs to. So a consumer can only guess from times.

`birth_stream` and `birth_seq` say which `NBIRTH` a message belongs to. They are our own properties and are not part of Sparkplug. Sparkplug allows custom properties, and a host that does not know them ignores them.

## Fields

"Metric 0" is the first metric in the list of the payload.

| field | where | type | meaning |
| --- | --- | --- | --- |
| `birth_stream` | property of metric 0 | `String` | Identifies the store that the numbers come from. It is a random UUID, lowercase, with hyphens, 36 characters. It is made when the store is created, not at process start. |
| `birth_seq` | property of metric 0 | `Int64` | Number of the `NBIRTH` that the message belongs to. Its range is 1 to 2^53 - 1. It never wraps. |

## Rules for the producer

- **SB1.** Each `NBIRTH` takes a new `birth_seq`, one higher than the last number from the store. This applies on first connection, on reconnect, on a Rebirth, and on a birth that Muninn sends on its own. A new store starts at 1. When a process starts with an existing store, it skips one number, so the next is two higher. No number is ever used for a second `NBIRTH`. When the largest number is reached, Muninn creates a new stream.
- **SB2.** Muninn writes the number to disk and waits until the disk confirms it (`fsync`) before it publishes the `NBIRTH`.
- **SB3.** If the store is missing or Muninn cannot read it, Muninn creates a new `birth_stream`, raises an alarm, and continues. If a write fails, Muninn creates a new stream at that moment and holds the stream and its numbers in memory; this is the only exception to SB2. When writes succeed again, Muninn saves this current stream and its last number. While it runs, it never returns to the old stream. If Muninn exits before writes succeed again, the next start reuses the old stream in the store; the numbers it takes remain new, and the consumer sees a stream change. Collection does not stop. Every run mode has a default location for the store. One store belongs to one running Muninn. To restore an old copy, delete the store instead; Muninn then starts a new stream.
- **SB4.** Every `NBIRTH`, `DBIRTH`, `NDATA`, `DDATA`, and `DDEATH` carries both properties on metric 0, and on no other metric. Muninn adds them after it has put the metrics in their final order (W29). Muninn sends no such message without a metric, and refuses a definition without members.
- **SB5.** All messages listed in SB4 sent from one `NBIRTH` until the next carry the birth number of that `NBIRTH`. A replayed message carries the current birth number, not the one under which the record was created. It keeps its `sample_stream` and `sample_seq`.
- **SB6.** The two properties are not part of the content of a record (W11, W23). They are not v2 fields (W22), and they are not a sample number.
- **SB7.** On an `NCMD` `Node Control/Rebirth` = true, Muninn starts no further DATA and no further replay, except a message already being sent. It sends `NBIRTH` and all `DBIRTH`s with the same `bdSeq` and a new `birth_seq`, and then resumes. All requests waiting when a birth begins are satisfied by that single birth. Requests that arrive after a birth begins are satisfied together by one additional birth.
- **SB8.** A Rebirth uses the last verified definition. Muninn verifies the definition on every new connection and every 60 seconds. If a valid definition has changed, Muninn sends a new birth on its own. If the definition does not match its proof, or the device has changed, Muninn sends an `NDEATH` and stops. If Muninn cannot read the registry, including when the file is missing, it raises an alarm and continues with the last verified definition; an operating setting can limit how long. The check reports "cannot read" and "does not match" as two distinct results. At process start, a definition that cannot be verified is rejected, as before. SB7 and SB8 are deployed together.
- **SB9.** The first `bdSeq` is 0. It increments by 1 for every CONNECT packet Muninn sends, including when the connection fails, and wraps from 255 to 0. Muninn stores it in every run mode, so a process restart does not repeat it. After a failed or lost connection, Muninn waits at least one second before the next CONNECT. `bdSeq` does not change on a Rebirth. If Muninn cannot store it, Muninn counts in memory and raises an alarm; until that is repaired, the edge does not meet the Sparkplug rule. The `NDEATH` carries `bdSeq` only, with the time it was built, and no birth number, because the Will is registered before the `NBIRTH` exists.
- **SB10.** Muninn treats the device as lost when the OPC UA connection has been down for a set time. The set time is a setting with a default of 10 seconds. That default does not come from a measurement. It then sends a `DDEATH` for the device with QoS 0, not retained. Until then, cycles still produce missing readings as before. After the `DDEATH`, Muninn sends no DATA and no replay for this device. It runs no read cycle and creates no sample record, so W9 assigns no number for this period. A single unreadable member is a missing reading and never a `DDEATH`. Without a device, there is no `DDEATH`: Muninn continues sending missing readings, and the process does not stop. Joining devices follow `q-wire-event-v2.md`, E35.
- **SB11.** A `DDEATH` carries exactly one metric: the first member, in definition order, declared by the device's `DBIRTH`. The metric carries its name, its datatype, `is_null`, the time Muninn builds the message, and the two birth properties. The payload carries the time it is sent. This metric is not a reading, and W1 to W7 and W25 to W36 do not apply to it. It has no `sample_stream`, `sample_seq`, `is_historical`, `definition_sha256`, `missing_reason`, `timestamp_origin`, `record_kind`, `Quality`, or `ua_statuscode`. The message takes the next `seq`. Sparkplug neither requires nor forbids this metric.
- **SB12.** When the OPC UA connection returns, Muninn sends `NBIRTH` and then `DBIRTH` on the same MQTT connection, with the same `bdSeq` and a new `birth_seq`, before any DATA. It then plans the replay again, as after a new MQTT connection. It does not send a `DBIRTH` alone, because Sparkplug expects the `DBIRTH` immediately after the `NBIRTH`. A Rebirth while the device is dead sends the `NBIRTH` without the `DBIRTH`.
- **SB21.** A single run (one cycle) uses the same session as a continuous run: Will, `NCMD` subscription, stored numbers, births, DATA, and an `NDEATH` at the end.
- **SB22.** When Muninn waits for a Primary Host, it keeps two times for that host: the time of the last accepted STATE and the time of the last accepted online STATE. It accepts an online STATE only when its time is equal to or later than the first. It accepts an offline STATE only when its time is equal to or later than the second. A rejected STATE changes neither time. A reconnect does not reset them.
- **SB23.** Test tools that act as a host send an `NCMD` with QoS 0, not retained, and without `seq`.

## Rules for the consumer

- **SB13.** A consumer reads the properties from metric 0 before it skips or filters any metric. Then this table applies:

  | metric 0 | other metrics | result |
  | --- | --- | --- |
  | both valid | none | numbered |
  | none | none | no number |
  | both valid | also carry them, with the same values | faulty |
  | one of the two keys appears twice in the property set of a single metric | any | faulty |
  | anything else, for example only one of the two, a wrong type, a value out of range, a null, or the properties only on another metric | any | faulty |

- **SB14.** For each edge, a consumer is set to require the number or not. It never decides this from the messages. When the number is required, a message without a number is faulty. A consumer that requires the number never falls back to judging without it.
- **SB15.** A consumer that requires the birth number uses no value from a faulty message, records it, raises an alarm, and does not count its `seq`. Because a faulty message can be a birth or a death, the consumer does not continue as if nothing arrived; it sets the edge to STALE and requests a Rebirth. This check runs before W22. A message that is malformed only under W22 still counts its `seq`, as before.
- **SB16.** Within one `birth_stream`, the larger `birth_seq` is the later birth. `birth_seq` numbers can have gaps; a gap means nothing.
- **SB17.** Two different streams have no order. A consumer must not decide which one is current from times or from the order of arrival alone. The JSON bridge asks the edge with a Rebirth; its contract has the steps.
- **SB18.** A consumer that does not require the birth number may ignore both properties and keep its current session rules, except where SB20 requires it to read them. It must not reject a message only because the properties are missing or faulty. If it uses the birth number to tell which birth a message belongs to, SB24 applies. Leaving a message out under SB24 is not a rejection under this rule.
- **SB19.** A `DDEATH` counts its `seq`. The consumer ends the device immediately, even when an earlier `seq` is still missing, and does not treat its metric as a value or a missing reading. DATA of the same session with a later `seq` is rejected until a new `DBIRTH`. Late DATA with an earlier `seq` is still accepted as a record, but never as the current value. A `DBIRTH` with an earlier `seq` does not bring the device back. The end time is the payload timestamp of the `DDEATH`.
- **SB20.** When an `NBIRTH` repeats the current `bdSeq`, a consumer that judges by `bdSeq` reads the birth number. A valid larger `birth_seq` in the same stream is a new birth and not a fault, even when the consumer saw no `NCMD`. In every other case, the consumer keeps its current rule. The same `bdSeq` alone does not prove the same connection, because `bdSeq` wraps.
- **SB24.** A consumer that does not require the birth number, but uses a valid one to tell which birth a message belongs to, decides this before the message changes any state.
  - (a) A message with the birth number of the last accepted `NBIRTH` belongs to the current birth. This is checked first.
  - (b) A message belongs to an earlier birth when it has the birth number of the `NBIRTH` accepted just before the last one. It also belongs to an earlier birth when it is in the same stream as the last accepted `NBIRTH` or the one just before it and has a smaller `birth_seq` than that `NBIRTH`. Such a message, including an `NBIRTH`, does not change the values, the `seq`, or the death or return of a device in the current birth. A consumer that keeps records may write it as a record or a death of its own birth when it still knows that birth. Otherwise the consumer leaves it out and may count it.
  - (c) A message other than an `NBIRTH` with a larger `birth_seq` in the stream of the last accepted `NBIRTH` shows that the consumer has not seen its `NBIRTH`. The consumer does not add it to the current birth. An `NBIRTH` in the same stream with a smaller `birth_seq` than a message already seen this way does not start normal processing again. When that message is a `DDEATH`, a later `NBIRTH` with the same birth number, and a `DBIRTH` of that birth sent before the `DDEATH`, do not bring the device back.
  - (d) Every other birth number has no order (SB17). The consumer keeps its current session rules.

## Consumers

| consumer | what this file requires | needed before Muninn sends it |
| --- | --- | --- |
| JSON bridge | Requires the number per edge (SB13 to SB17), SB19. | yes |
| `vor` | SB18, SB19, SB24. Today it drops its cached values at a `DDEATH` but accepts `DATA` after it. | yes |
| `forseti` bridge | SB18, SB19, SB20, SB24. Today it refuses a `DDEATH`, and ends the session as `session-ambiguous` when an `NBIRTH` repeats the `bdSeq` without an `NCMD`. | yes |

## Rollout order

1. Deploy the consumers. They still accept messages without numbers.
2. Deploy Muninn with this file.
3. For each edge, set the JSON bridge to require the number.

To go back, take the setting of step 3 back first, then Muninn, then the consumers.

## Contract tests

| case | expected |
| --- | --- |
| New store, then a process restart | The first number is 1; the restart skips one number. |
| First start, reconnect, Rebirth, own birth | Each `NBIRTH` has a larger number, and all messages after it carry it. |
| Process killed between the write and the publish | The number is not used again; the next is larger. |
| Store deleted | New `birth_stream`, alarm, and collection goes on. |
| Store not writable, then writable again | New `birth_stream` in memory, alarm, and collection goes on. Then the same stream is stored. |
| Replayed record after a reconnect | Current `birth_seq` and original `sample_seq`. |
| Metrics put in time order | The properties are on the metric that is first in the sent list. |
| `NDEATH` | `bdSeq` only. |
| Two Rebirth requests wait before a birth begins | one new birth |
| A Rebirth request arrives after a birth has begun | one more birth with a larger number; no DATA between an `NBIRTH` and its `DBIRTH`s |
| Primary Host sends online at 100, offline at 200, online at 150 | the last one is rejected |
| Single run | Will, birth, DATA, and `NDEATH` like a session |
| Registry not readable at a Rebirth | Birth with the last verified definition, and an alarm. |
| OPC UA down for longer than the set time, then back | One `DDEATH` with one null metric, no `DATA`, then `NBIRTH`, `DBIRTH`, `DATA`, and the stored records as replays. |
| OPC UA down for longer than the set time, no device | Missing readings in `NDATA`; the process does not end. |
| One member cannot be read | Missing reading, no `DDEATH`. |
| Rebirth while the device is dead | `NBIRTH` without `DBIRTH`. |
| Consumer: each faulty form of the table in SB13 | No value used, recorded, alarm, edge STALE, and a Rebirth request when the number is required. |
| Consumer: `DDEATH`, then `DATA` of the device, then a new birth | `DATA` is refused, then accepted after the `DBIRTH`; the null metric appears nowhere as a value. |
| Consumer: `DDEATH` with `seq` 4 arrives before DATA with `seq` 3 | device ends at once; the DATA is kept as a record and is never the current value |
| Consumer that uses the birth number: a `DATA`, `DBIRTH`, or `DDEATH` from an earlier birth arrives after the new `NBIRTH` and `DBIRTH` | Current values, current `seq`, and the device state in the current birth do not change. |
| Consumer that uses the birth number: a `DBIRTH` with a larger `birth_seq` in the same stream arrives without its `NBIRTH` | Not added to the current birth; handled as a missed `NBIRTH`. |
| Consumer that uses the birth number: births 10 and 11 of stream A, then birth 1 of a new stream B, then a late `DDEATH` of birth 10 of stream A | The device stays alive in the current birth. |
| Consumer that uses the birth number: the `DDEATH` of birth 11 arrives before the `NBIRTH`, `DBIRTH`, and `DATA` of birth 11 | The device stays dead; the `DATA` is never the current value. |
| Consumer that ignores the number | Same result with and without the two properties. |

## Open before acceptance

- The TCK has not been run against a `DDEATH` with this metric. If it rejects the metric, SB11 changes before acceptance.
- No joining controller has been tested.

## Limits

- If an old copy of the store is put back without deleting it, numbers can repeat. A consumer can then show wrong values for a short time until it notices.
- SB24 does not say how many earlier births a consumer remembers. A consumer that remembers one loses the record of a message that arrives after two later `NBIRTH`s. How often this happens was not measured.
- The numbers do not show how many messages were lost. `seq` and `sample_seq` do that.
- The properties add about 74 to 76 bytes to a message, measured with 20 members of type `Double`.
- The official Sparkplug TCK 3.0.0 has an error in its optional check of property types: it compares the datatype code with the protobuf field number. A `String` property therefore fails there, although it follows the specification.
- No host of another vendor was tested, except the Tahu host library: it read these messages without a fault and asked for no Rebirth.
