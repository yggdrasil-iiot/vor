# Q-wire event v2: joining results and intake records

## Status

- Version: 2
- Draft, 2026-12-25, last changed 2026-12-31. It has not been checked with a real joining controller. The consumers in the table "Consumers" are implemented. Muninn sends these records only with `--joining-results`, which is for tests.
- Replaces version 1 (`q-wire-event.md`), which nobody implemented. Version 1 stays as a record of an experiment.
- Removed from version 1: the rules that confirm a time when no result is missing (`through`, `time-order`, `Intake/ServerTime`, `Intake/EventDelayMs`, E13, E18, E20 to E26). They depend on server behavior that OPC UA does not guarantee, and no real controller has been tested.
- Rule numbers match version 1. Any number absent here has been removed. E32 to E36 are new. E35, E36 and the birth number are not implemented.
- Owner: `muninn` (the producer).
- Consumers: `vor`, the `forseti` bridge and engine, the `sparkplug-governance-lab` JSON bridge, `muninn-confirm`.
- Base: `q-wire.md` (v1, W1 to W8) and `q-wire-v2.md` (W9 to W24). `q-wire-session.md` adds the birth number and the `DDEATH` (SB1 to SB24). The table "Which Q-wire rules apply" states which of those rules hold here.
- Design: `../design/2026-12-25-joining-result-events.md`.
- Change rule: this file may change while it is a draft. Once accepted, any change to a field or rule requires a new version.

## Why

A joining system reports results as OPC UA events, can send the same result more than once, and can send a single result only inside a grouped result. Q-wire v2 numbers read cycles. It cannot carry a record that exists because an event happens.

`sample_seq` shows what is lost after Muninn numbers it. It does not show a result that never reaches Muninn. Muninn reports each loss signal it receives. The absence of a signal does not prove that nothing is missing.

## Scope

- One message carries one joining result, or one entry about the intake itself.
- The records come from their own edge node and their own device. That edge node sends no samples.
- Muninn only subscribes and reads. It calls no method, writes nothing, and never asks for a result again.
- Not in this contract: torque and angle curves, step results, batch and job results, how a consumer assigns a result to a vehicle, how many results a vehicle needs, and storage confirmation (`store-confirmation.md`, which applies unchanged).

## What this takes from the standards

- The payload uses Sparkplug B 3.0: birth and death, `seq`, data types, properties, and `is_historical` for a record sent later.
- `record_kind`, `sample_stream`, `sample_seq`, the `Intake/` metrics, and all E rules are our own. They are not part of Sparkplug.
- Sparkplug describes current values and their changes. A Sparkplug host that does not know this contract reads a live joining result as the current value of its metrics. Such a host must not subscribe to this edge node.
- Result names and codes follow OPC 40001-101 and OPC 40450-1. This contract covers only single results (`SINGLE_RESULT`). It uses nothing from OPC 40451-1.
- This contract does not cover batch results, job results, or the expected number of joints. It cannot answer whether all joints of a battery pack are tightened.

## Fields on every metric

| Field | Where | Type | Presence | Meaning |
| --- | --- | --- | --- | --- |
| `record_kind` | metric property | `String` | every metric of a `DDATA` and of the `DBIRTH` | `joining-result`, `intake-coverage`, or, in the `DBIRTH` only, `declaration`. |
| `sample_stream`, `sample_seq` | as in v2 | as in v2 | every metric of a `DDATA` | The stream and number of the record. |
| `is_historical`, `definition_sha256` | as in v2 | as in v2 | as in v2 | The message is a replay, and the definition it was read under. A record stored while the session was down is sent as a replay, also the first time. |

Every `NBIRTH`, `DBIRTH`, `DDATA` and `DDEATH` also carries `birth_stream` and `birth_seq` on metric 0 (`q-wire-session.md`). They are the only properties that may differ between the metrics of one message for this reason. They are not part of the content of a record, and E30 does not count them as a difference.

`sampled_at` is not used. The `NBIRTH` is the same as in Q-wire and carries no `record_kind`.

Sparkplug 3.0 requires a timestamp on every metric of an `NBIRTH`, a `DBIRTH`, and a `DDATA` (`tck-id-payloads-name-birth-data-requirement`). Every metric of a joining result uses the event `Time` (E7). Every `Intake/` metric uses the time when Muninn makes the record. Every metric of an `NBIRTH` or `DBIRTH` uses the birth time. Those two times come from Muninn's clock. They are never event times, and a consumer draws no conclusion about a result from them. All metrics of one `DDATA` share the same timestamp. A replay keeps that timestamp.

## Intake metrics

An `intake-coverage` record carries exactly the metrics listed for its entry. Only the metrics marked "may be missing" may be `is_null`, with `missing_reason` `not-provided`. Times are epoch milliseconds, rounded down, in `Int64`. An `idle` record carries `Intake/Entry` only.

| Metric | Type | Entry | Meaning |
| --- | --- | --- | --- |
| `Intake/Entry` | `String` | all | `opened`, `idle`, `lost`, or `rejected`. |
| `Intake/ConfigSha256` | `String` | `opened` | SHA-256 of the intake configuration file, 64 lowercase hex characters. |
| `Intake/Reason` | `String` | `lost`, `rejected` | See the reason tables. |
| `Intake/EventTime` | `Int64` | `rejected` | The event `Time`. May be missing. |
| `Intake/ResultId` | `String` | `rejected` | `ResultId` as received. May be missing. |
| `Intake/SequenceNumber` | `String` | `rejected` | `SequenceNumber` as in E9. May be missing. |

Names that start with `Intake/` are reserved. A governed definition must not contain one. These metrics are not in the governed definition, and egress validation accepts exactly the names and types of this table.

## Rules

### Messages

- **E1.** One device sends all records of one intake configuration. Every `DDATA` of that device follows this contract. A new configuration starts a new process and so a new stream.
- **E2.** The `DBIRTH` declares every member of the governed definition and every metric of the intake table. Each metric has a timestamp, is `is_null`, and sets `missing_reason` to `no-record` and `record_kind` to `declaration`. It carries no sample number and never carries an earlier result.
- **E3.** A `joining-result` record carries every member of the governed definition and no `Intake/` metric. An `intake-coverage` record carries `Intake/` metrics only. A record is checked as a whole before it is stored; no single metric is dropped from it.
- **E4.** Muninn stores each record before sending it. While Muninn cannot store a record, it stores and sends nothing after it. Results and intake entries share one stream and one numbering, in the order Muninn receives what they report. For notifications of one subscription, that is the order in E12. Record 0 of a stream is `opened`.
- **E5.** `record_kind` is part of the content of a record (W11).

### Joining results

- **E6.** Each result Muninn receives becomes one record, even when Muninn receives the same `ResultId` again. Muninn does not remove duplicates because a controller may reuse an ID. Each received result event becomes one `joining-result` or one `rejected`, never both. The only exception is when Muninn's own queue drops items while the store cannot be written. Those items become no record of their own. One `lost` with `store-failed` stands in their place (E15).
- **E7.** The metric timestamp of every member is the event `Time`, also on a member without a value. `ua_statuscode`, `Quality`, and `ua_server_timestamp` are absent, because the event carries none for these fields.
- **E8.** A member the server did not send is `is_null` with a `missing_reason`. Muninn fills in no default, no vehicle from a time or a visit, and no position from the order of arrival. It converts no unit. The intake configuration names the source item, the unit, and the type of every member.
- **E9.** `SequenceNumber` is sent as a `String` of decimal digits, 0 to 18446744073709551615, without leading zeros. Its source is `UInt64`, and a consumer that reads numbers as binary64 cannot hold every value.
- **E10.** The governed definition contains at least `ResultId` (`String`) and `IsPartial` (`Boolean`). When `IsPartial` is missing on the wire, the consumer reads the result as final.

New missing reasons:

| Value | When |
| --- | --- |
| `not-provided` | The server did not send the item. |
| `ambiguous` | More than one item matches the configured selection. |
| `unit-mismatch` | The unit is absent or is not the configured one. `NamespaceUri` and `UnitId` are both compared. |
| `no-record` | A `DBIRTH` declares the metric. |

`type-mismatch` from v1 also applies. A consumer treats an unknown reason as missing and keeps the raw string.

### Intake entries

- **E11.** The events are a monitored item of one subscription. Muninn does not start the intake if the item is not created.
- **E12.** Muninn writes `opened` once the event item of a new subscription exists. No record reporting anything received on that subscription has a lower number. Muninn processes a subscription's notifications in the order of their OPC UA sequence numbers, even when they arrive out of order. When a notification is missing, nothing after it receives a number until `Republish` fetches it or Muninn writes `lost` in its place.
- **E14.** When no record was written for a fixed interval, Muninn writes an `idle`. It says nothing about the intake. It gives a stored last record a chance to be confirmed or sent again (`store-confirmation.md`, C14), as long as the confirmer runs. The interval is an operating setting.
- **E15.** `lost` is written for every loss signal, at the place in the order where the signal was received. When Muninn's own queue had to drop something, `lost` stands where the dropped items would have stood. A new subscription is never dropped from that queue. A loss signal of a subscription that was already replaced needs no `lost`.
- **E16.** Results of a replaced subscription that arrive late are sent like any other result.
- **E17.** If neither a notification nor a subscription keep-alive arrives within the expected time, Muninn reads `ServerStatus.CurrentTime` to test the connection. If the read fails, Muninn waits for the connection. If reads succeed and the subscription stays silent, Muninn writes `lost` with `subscription-silent` and subscribes again. Muninn does not send the value it reads.
- **E35.** When Muninn treats the device as lost (SB10), it sends a `DDEATH` for the joining device as well. The statement in SB10 that no record is created does not apply here: the intake still stores what it has to report, such as a `lost`. While the device is dead, Muninn writes no `idle`; this takes precedence over E14. Muninn sends nothing for the device while it is dead, not even a replay. When the connection returns, Muninn sends `NBIRTH` and `DBIRTH`, and then sends every unconfirmed stored record as a replay. The existing limits remain: a record of another definition (W16), a record of W35, and a record that the store has dropped are not sent. Muninn raises an alarm that names their numbers. A `DDEATH` is not a loss signal and says nothing about missing results.
- **E36.** A silent subscription on a working connection (E17) is no reason for a `DDEATH`.

Loss reasons:

| Value | When |
| --- | --- |
| `subscription-lost` | The server ended the subscription, or it could not be transferred. |
| `subscription-silent` | The connection works, but the subscription is silent. |
| `queue-overflow` | The server reported an event queue overflow. |
| `notification-lost` | A notification is missing and cannot be fetched again. |
| `store-failed` | Muninn's own queue dropped items because the store could not be written in time. |

Rejection reasons. The first reason in this order that fits is used.

| Value | When |
| --- | --- |
| `undecodable` | The event or the result could not be decoded. |
| `requested-result` | The event is a `RequestedResultEventType`. Muninn checks the type of every received event and does not rely on a filter in the server. |
| `time-missing` | The event has no `Time`. |
| `result-id-missing` | `ResultId` is absent, empty, or `NA`. |
| `classification-missing` | `Classification` is absent and the intake configuration does not allow it. |
| `unsupported-classification` | `Classification` is not 1 (`SINGLE_RESULT`). |

A consumer treats an unknown reason of either table like the known ones and keeps the raw string.

### What a consumer may conclude

These rules work on the set of records a consumer holds, ordered by number. The order of arrival does not matter.

- **E19.** No record of this contract is a current value. A consumer does not cache one, and does not publish one as current. This includes the `DBIRTH`.
- **E27.** A `rejected` is a result that exists but cannot be used. For a visit that contains its `Intake/EventTime`, a consumer does not report all results as usable. If that time is missing, the consumer shows the `rejected` without assigning it to a visit.
- **E28.** The key of a result is (group, edge, device, `ResultId`). It is not the record identity of W10. Records with the same key are compared by the datatype and value of their members, without the event `Time` and without `missing_reason`. A missing `IsPartial` is treated as `false` in comparisons, because it means a final result (E10). Two records that differ only in this way are the same. The conclusion is made on all records with the key and is the same in every order of arrival:

| Records with the key | Conclusion |
| --- | --- |
| all the same | duplicates of one result |
| partial ones and one final content | the final one is used, the partial ones are kept as history |
| only partial ones, not all the same | all are kept |
| two or more different final contents | `result-conflict`; all are kept and none is chosen |

- **E29.** A gap in `SequenceNumber` is a hint, not proof. The specification does not say when the counter wraps or restarts.
- **E33.** A consumer never concludes from these records that no result is missing. This holds even when all numbers are present and no `lost` appears among them. A consumer may state only what the records show: a result was received, a result was received and cannot be used (`rejected`), Muninn received a loss signal (`lost`), a subscription started (`opened`), or a record is missing (a gap in `sample_seq`).
- **E34.** A `lost` does not say how many results are missing or what times they have. Missing results can be earlier than the last result received before that `lost`. A consumer shows a `lost` as it is and does not limit it to a period of time.

### Malformed messages

- **E30.** W22 applies to every `DDATA` of this device, even when no metric carries a v2 field. A message is also malformed in each of these cases:
  - `sample_stream` is not a lowercase UUID with hyphens.
  - `record_kind` is missing from a metric, differs between metrics, or is `declaration` in a `DDATA`.
  - A metric appears twice.
  - A metric has no timestamp, or the timestamps differ.
  - Members and `Intake/` metrics are mixed.
  - A result lacks a member of the definition or has a member with a different type.
  - An intake record does not carry the exact metrics of its entry with their types.
  - An intake metric is `is_null` and is not marked "may be missing".
  - `Intake/ConfigSha256` is not 64 lowercase hex characters.

  A consumer uses nothing from a malformed message, records the refusal, and still counts its `seq`. The number a malformed message claims is not evidence for any number. A valid message with the same number stands, whether it arrives before or after the malformed one.
- **E31.** A message with an unknown `record_kind`, or an `intake-coverage` record with an unknown `Intake/Entry`, is not malformed for that reason. The consumer does not use its content and records that it does not understand the message. The rules for the numbers, for a single `record_kind`, for the timestamps, and for a metric that appears twice (E30) still apply to it. If it breaks any of those rules, it is malformed.
- **E32.** A live message that carries `definition_sha256` is not malformed. The property is ignored.

## Which Q-wire rules apply

| Rule | Here |
| --- | --- |
| W1, W2 | Apply, with the new reasons above. |
| W3 | Applies to status, quality, and server timestamp: none was received, so none is sent. Every metric has a timestamp (see "Fields on every metric"). |
| W4 | No case for the status. The timestamp follows E7. |
| W5 | Does not apply. Every record is complete, and there is no current value. |
| W6 | Applies to members. `Intake/` metrics are checked against this file. |
| W7 | Replaced by E2. |
| W8 | Applies. |
| W9 | Replaced by E4 and E6. A new process start still starts a new stream at 0. |
| W10 to W12 | Apply. Where they say sample or read, read record. |
| W13 | A `DBIRTH` carries no number. The rest is replaced by E2. |
| W14 to W17 | Apply. A record left behind by a changed definition (W16) stays missing. |
| W18, W20, W21 | Replaced by E33 and E34. Consecutive numbers alone prove only that nothing was lost after Muninn numbered it. |
| W19 | Applies. |
| W22 | Applies, extended by E30 to E32. |
| W23 | Applies. Neither message is evidence. |
| W24 | Replaced by E19. |
| SB1 to SB9 and SB13 to SB24 | Apply. |
| SB10 | Changed by E35. |
| SB11 and SB12 | Apply. The metric of the `DDEATH` has no `record_kind`. |

The two differences listed under "Known deviations" in `q-wire-v2.md` are not allowed here for `vor` and `forseti`: a refused message is recorded, and a number in conflict never counts as delivered. `muninn-confirm` keeps confirming what is stored (C1, C10); a confirmation says nothing about a conflict.

## Consumers

| Consumer | What this contract requires of it |
| --- | --- |
| `vor` | Check `seq`. Cache nothing of a device whose `DBIRTH` carries `record_kind`, also when a later message lacks it. Record a refused message (E30). |
| `sparkplug-governance-lab` JSON bridge | Publish nothing of such a device. |
| `forseti` bridge | Know the registered devices of this contract. Check what a message shows by itself: the numbers, one `record_kind`, no mixture, one timestamp. Carry the group, `record_kind`, `sample_stream`, `sample_seq`, and `is_historical` into the record it writes. |
| `forseti` engine | Check completeness and types against the definition and the intake table. Keep these records out of the period coverage, out of the sample number rule (S12), and out of the event time of other devices. Apply E19, E27 to E29, E33, and E34, and record each message that E31 does not understand. A result with `IsSimulated` true is not production evidence. |
| `muninn-confirm` | No change expected. It confirms by number. This must be tested with these records. |

As of 2026-12-28, the changes in `vor` (vor#32), the JSON bridge (sparkplug-governance-lab#44), and the `forseti` bridge and engine (forseti#68, forseti#69, forseti#75) are merged. They were tested with made-up records, not with records from Muninn; `muninn-confirm` has not been tested with these records.

## Rollout order

1. Deploy every consumer change of the table above on that broker.
2. Register the new device with the bridge (its definition hash) and in Forseti's routing.
3. Turn the joining mode on in Muninn.

A consumer that does not know `record_kind` takes a joining result for a current value.

## Contract tests

The producer and consumers share no code. Each side builds its own payloads from this file. `q-wire-event-v2-cases.md` describes the shared test cases for consumers. The table also contains cases for Muninn itself.

| Case | Expected |
| --- | --- |
| result with every member | one `DDATA`, all members, one timestamp |
| result without a vehicle after a result with one | the vehicle is missing with `not-provided`; the earlier vehicle is not used |
| same `ResultId` twice | two records; the consumer applies E28 in both orders |
| `SequenceNumber` of 2^64 - 1 | the same digits at the end |
| two torque items match, or the unit is another one | `ambiguous`, `unit-mismatch` |
| batch result, no `Classification`, `ResultId` `NA` | `rejected` with its reason |
| a notification is missing and `Republish` is slow | nothing after it gets a number until it is there or `lost` is written |
| the store fails | nothing after it is stored or sent (E4); `lost` with `store-failed` when Muninn's queue drops items (E15) |
| a late result from a replaced subscription, with a readable `Time` | sent like any other result |
| restart, lost store, or an unknown earlier stream | a new stream that starts with `opened` |
| unknown `record_kind` or `Intake/Entry` | content not used, and recorded as not understood |
| all numbers present and no `lost` | the consumer still does not conclude that no result is missing |
| two different messages with one number | a conflict (W23); neither is used |
| a valid message and a malformed one with the same number, in both orders | the valid one stands |
| mixed or missing `record_kind`, or no v2 field at all | malformed and recorded |
| OPC UA is down longer than the set time with stored records waiting, same definition, within store limits | `DDEATH`; nothing sent; after the new birth, the records are sent as replays with none missing |
| The definition changes while the device is dead | records of the old definition are not sent; an alarm names their numbers |
| Subscription silent, connection works | `lost` with `subscription-silent`, no `DDEATH` |
| Consumer, `DDEATH` of a joining device | No value appears, and no result counts as missing because of it |
| replayed result and `DBIRTH` in `vor` and the JSON bridge | no current value appears |

## Evidence

- An unpublished experiment decoded results against the official OPC UA model files. It used a test server, not a real controller.
- In another experiment with Milo 1.1.8, results were lost when an event queue overflowed, when a subscription expired, when the server restarted, and when the reader was killed. The client received a loss signal for an overflow and for an expired subscription. A killed or restarted reader left no signal. The new stream starts with `opened`.
- A second implementation of the consumer rules in Muninn's tests checked the shared cases. `vor`, the JSON bridge, and `forseti` test the shared cases with their own code.
- On 2026-12-28, a public OPC UA joining simulator was surveyed. It is one simulator, not a real controller. Depending on a setting, it sent single results as their own events, or only inside a batch, sync, or job result. A final torque was present only in results that completed several steps with a good evaluation. It accepted an event filter with `Not(OfType RequestedResultEventType)` with a good status and then sent no event at all. It reported a queue overflow as an event on the same subscription. Details are in section 4 of the design.
- Muninn uses a server filter with only `OfType JoiningSystemResultReadyEventType`. It distinguishes requested results after they arrive.
- The surveyed simulator dropped results from an event queue of size 1 without any signal. With sizes 2 and 5, it reported each overflow. Muninn therefore refuses an event queue smaller than 2.
- On 2026-12-28, Muninn's test implementation ran between that simulator, a real MQTT broker, the `forseti` bridge, and Kafka. A second OPC UA client on the simulator was the reference. The cases were a broker outage, a short and a long OPC UA outage, a silent subscription, a killed Muninn, a restarted server, and a queue overflow. Every stored record reached Kafka. Results were missing only in the silent subscription and overflow cases, and both left a `lost` record. Details are in section 4 of the design.

## Limits and open points

- No real joining controller has been tested. It is not known which devices send `Classification`, `AssociatedEntities`, and `SequenceNumber`.
- A result that the server drops without a signal, or never reports, is not visible here. A gap in `SequenceNumber` can be a hint (E29).
- Before this contract is accepted, one real device must be checked: which fields it sends, whether it reports single results as their own events, and how it reports an overflow.
- The version 1 rules for a confirmed time can return as a new version after a real device is shown to meet the server conditions listed there.
- Open: the `idle` interval, the expected time in E17, the subscription queue size and lifetime, and the other members of the first governed definition. A server with several tools needs a member that names the tool.
- No message size or rate has been measured for these records.
- A single result that comes only inside a grouped result is not in these records. The grouped result becomes one `rejected`. When all single results also come as their own events, the grouped result still becomes a `rejected`, and E27 then applies to that visit.
- A filter in the server can exclude every result without an error. Muninn cannot tell this from a time without results.
