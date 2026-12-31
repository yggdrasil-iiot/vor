# Q-wire v3: every member once, each with a timestamp

## Status

- Version: 3
- Draft, 2026-12-28, last changed 2026-12-31. The owner approved this draft on 2026-12-31 as the basis for implementation. It is not implemented.
- v3 is used together with `q-wire-session.md`: the birth number and the `DDEATH`. The two are deployed as one step in Muninn.
- Change rule: after acceptance, a change to a field or a rule of this file is a new version.
- Owner: `muninn` (the producer)
- Consumers: `vor`, the `forseti` bridge, the `sparkplug-governance-lab` JSON bridge
- Base: `q-wire.md` (v1, rules W1 to W8) and `q-wire-v2.md` (v2, rules W9 to W24) stay unedited. Their rules stay in force, except for the changes that W25 (to W3), W30 (to W11 and W23), and W32 (to W4 and W9) make.

## Why

- Sparkplug 3.0 requires a timestamp on every metric of an `NBIRTH`, a `DBIRTH`, an `NDATA`, and a `DDATA` (`tck-id-payloads-name-birth-data-requirement`).
- Muninn sends none when it received no OPC UA source timestamp. This happens when a read fails or times out, and when the server returns no source timestamp.
- Sparkplug does not say in a rule which time the metric timestamp must be. A non-normative comment says that it is the time when the value was captured.
- Filling the gap without a mark is not safe, because consumers use the metric timestamp as the source time:
  - `vor` could accept a value of unknown age as fresh.
  - The `forseti` bridge takes the largest usable metric timestamp of a live sample message as its event time, so the event time could move.
  - The JSON bridge would publish the time as `sourceTime`.

## Scope

- v3 applies to every sample metric of a `DBIRTH`, an `NDATA`, a `DDATA`, and an `NBIRTH` without a device, with and without `--reconnect`, live and replayed.
- With a device, the metrics of an `NBIRTH` are not readings. They carry the time when they were built and no mark. Without a device, the `NBIRTH` also declares the members (W36). Those metrics are readings, and W25 to W35 apply to them as to the metrics of a `DBIRTH`.
- The metric of a `DDEATH` is not a reading (SB11). W25 to W36 do not apply to it.
- Joining devices follow `q-wire-event-v2.md`. It already sets a timestamp on every metric. W25 to W36 do not apply to them.
- The payload timestamp does not change. It is taken when the payload is built for sending.

## Field

| field | where | type | presence | meaning |
| --- | --- | --- | --- | --- |
| `timestamp_origin` | metric property | `String` | on every sample metric that is sent without a received source timestamp, including `member-absent` and `duplicate-name`, and on no other metric | The metric timestamp is not an OPC UA source timestamp. The only value is `muninn-read-start`: Muninn's clock at the start of the read cycle. |

## Rules (v3)

- **W25.** Every sample metric has a timestamp in UTC epoch milliseconds. It is the OPC UA source timestamp when one was received. Otherwise it is the time of Muninn's clock at the start of the read cycle (the substitute time), and the metric carries `timestamp_origin = muninn-read-start`. This is the only exception to "Nothing is synthesised" in W3. The conditions of W3 for `ua_statuscode`, `Quality`, and `ua_server_timestamp` stay. W25 also applies to a missing metric (W4), which keeps every status and timestamp that was received, except in W32.
- **W26.** A metric with a received source timestamp never carries `timestamp_origin`, also when the reading is missing. W32 is the only exception.
- **W27.** All marked metrics of one message have the same substitute time. Muninn takes it once, before the first read of the cycle, and never takes it when it encodes a message. Two messages built from the same read have the same substitute time. A numbered record carries it, also in the store, and every v3 message of that record has the same substitute time and the same mark. This includes a record that an older Muninn stored: the store already holds the time. Muninn does not correct it when the read takes long or when the clock changes.
- **W28.** The property key decides, not its value. A metric that carries `timestamp_origin` has no source timestamp. A consumer judges a marked metric exactly as it judges the same metric without a timestamp today. It does not use the substitute time to judge age or skew, as an event time, as a bound of a gap, or to order readings, and does not pass it on as a source time. This also applies to a `DBIRTH` and to an `NDATA`. A marked live metric still replaces the current value of its key (W5).

| metric timestamp | `timestamp_origin` | source timestamp for the consumer |
| --- | --- | --- |
| present | absent | the metric timestamp |
| present | `muninn-read-start` | none |
| present | unknown value, another type, or null | none; the consumer records the fault |
| absent | absent | none, as in v1 and v2 |
| absent | present | none; the consumer records the fault |

A key that occurs more than once counts as present, whatever its values and their order: the metric has no source timestamp. The consumer records the fault when it can see the repetition. The Tahu decoder keeps only the last value of a repeated key, so a consumer that uses it cannot. When a consumer cannot decode the properties of a metric, it refuses the message. It does not read this as an absent mark. The refused message counts as lost, and the consumer applies its rule for a gap in `seq`.

- **W29.** Muninn lists the sample metrics of a message in ascending order of their timestamps. Metrics with the same timestamp keep the order of the members in the definition, or in a record of an older Muninn the stored order. The order says nothing about which reading came first, and a consumer does not rely on it.
- **W30.** For W11 and W23, the time of a metric is its received source timestamp or none. The substitute time, `timestamp_origin`, and the order of the metrics are not part of the content of a record. The duty of W23 stays. So a record that an older Muninn sent without a timestamp and a newer one sends again with a mark is no conflict.
- **W31.** `timestamp_origin` is not a v2 field for W22. A `DDATA` that carries it and no v2 field is not malformed. A `DDATA` that carries a v2 field is judged by W22 as before.
- **W32.** Every sample message carries exactly one metric for each member of the definition, and no other sample metric. Muninn looks for the variables with the name of the member, by the exact name:

| variables with the name | metric |
| --- | --- |
| one, with the declared datatype | the reading, or a missing metric with the reason of v1 |
| one, and its datatype cannot be read | missing, `read-failed` or `read-timeout` (v1) |
| one, with another datatype | missing, `type-mismatch`, also when the read of its value fails; it keeps the status and timestamps that were received (W4) |
| none | missing, `member-absent` |
| more than one, whatever their datatypes | missing, `duplicate-name`; Muninn cannot tell which one is meant and uses none of them |

Muninn counts the variables before it reads them, so a variable that it cannot read also counts. A datatype that Muninn does not support is another datatype. A `member-absent` or `duplicate-name` metric has the declared datatype (W1). It carries no received status and no received timestamp, so it has the substitute time and the mark. Muninn logs the name when such a case starts and when it ends. The case of W9 in which a cycle has no conformant member to send no longer occurs. A variable whose name is not in the definition is not sent, as before, and is not read. Muninn sends the members that did not change too, because each message is the full result of one read cycle. This departs on purpose from the Sparkplug recommendation to send changes only.

- **W33.** Muninn counts over the complete list of variables that its browse can return. It checks the status of every response and follows every continuation point. It also counts a variable whose node id it cannot convert. When the browse fails or stays incomplete, this rule comes before W32: Muninn uses no value of that cycle and handles the cycle as a read that failed as a whole. With `--reconnect`, every member is then missing with the reason of the failure.
- **W34.** Muninn refuses a definition that has two members with the same name, at start and at every later birth, in the same way as a definition that does not verify. It also refuses a definition with a member whose declared datatype Muninn does not support.
- **W35.** Muninn does not send a record that an older Muninn stored with a repeated name. It treats the record like a record of W16: it is left out of the first replay and of every retry (C14 of `store-confirmation.md`). Leaving it out does not confirm it. A confirmation that was received, before or later, still counts (C10). Muninn logs it once. Its number stays missing on the wire, unless the older Muninn already sent it. Muninn sends any other stored record with the members it holds; W32 does not add members to it (W11).
- **W36.** When Muninn sends without a device, the `NBIRTH` declares every member of the definition from one read cycle, under W25 to W35: the reading or a missing metric. It is not a record and takes no `sample_seq`. Before v3, the members appeared only in the `NDATA`. Sparkplug requires that the `NBIRTH` contain every metric that the edge node sends. The order of W29 covers the full list of this `NBIRTH`, including `bdSeq`, `governed_definition`, and `Node Control/Rebirth`, which carry the time they were built. In an `NBIRTH` without a device, control metrics precede members with the same timestamp. A consumer finds these by name, not by position. Without a device, Muninn rejects a definition with a member named `bdSeq` or `governed_definition`, or whose name starts with `Node Control/`.

**Reason for W29.** Sparkplug 3.0 requires that metrics with `is_historical = false` are in chronological order in the list of a payload (`tck-id-operational-behavior-data-publish-nbirth-order`, `tck-id-operational-behavior-data-publish-dbirth-order`). The text before it speaks of several values of the same metric, but the rule names the whole list, and the Sparkplug conformance test compares neighbouring metrics whatever their names. That test looks only at metrics that carry `is_historical = false` explicitly. Muninn leaves the field out, so the test does not check its messages. Replayed metrics are outside that Sparkplug rule. Q-wire orders them the same way so that a record always looks the same.

**Reason for W32 when no variable is found.** Before v3 such a member was left out of the message. By W5 that means "no new reading", so a consumer kept the last value. In the JSON bridge it stayed `LIVE`. Sparkplug also requires that a `DBIRTH` declares every metric that the device will send.

**Reason for W32 when several are found.** An OPC UA `BrowseName` is a namespace and a name. Muninn uses the name only. So a server can offer two variables with the same name in different namespaces, for example when a vendor adds its own. The definition names no namespace, so nothing says which one is the member. Two variables are counted also when only one has the declared datatype, because the datatype does not prove which one is the member. Before v3, two readings that matched were both sent. The last one then stayed in the cache of `vor` and in the retained value of the JSON bridge. The `forseti` engine refused the whole message. For the same reason an old stored record with a repeated name has no use for a consumer: `vor` and the JSON bridge skip replayed values, and the engine refuses the message.

## Consumers

| consumer | what v3 requires of it |
| --- | --- |
| `vor` | Store a marked metric as a sample without a source timestamp, before it is judged. The status, the server timestamp, the value, and the missing reason stay. Add `member-absent` and `duplicate-name` to the known missing reasons. |
| `forseti` bridge | Leave the source time out of the member it writes, and leave a marked metric out of the event time of the message. The event time is also used for a `DBIRTH`, for the bounds of a `seq-gap`, and for the end of a session. The format of the record it writes does not change. The engine adds `member-absent` and `duplicate-name` to the known missing reasons. |
| `sparkplug-governance-lab` JSON bridge | Leave out `sourceTime` for a marked metric, as it does today for a metric without a timestamp. This includes quarantined values and values it publishes again as stale. |

A consumer that does not know these reasons still reads the metric as missing (v1).

`store-confirmation.md` does not change. It does not use metric timestamps.

## Known limits of conflict detection

- No consumer checks all of W23 today. The `forseti` engine compares the value, the status code, and the two OPC UA timestamps of a sample. It does not compare `Quality`, `missing_reason`, or the datatype. Two messages with the same number, no source timestamp, and different values can both count for the number.
- v3 does not change this. The duty of W23 stays, and a consumer that does not compare all of the content must not claim that it finds every conflict. v3 adds only that the change from an older Muninn to v3 causes no false conflict.
- The deviation of `vor` from W22 that `q-wire-v2.md` lists is closed: `vor` now counts and logs a malformed message.
- The JSON bridge must check W22 for the whole message before it publishes a value. Its merged version judges `is_historical` for each metric and does not compare the sample numbers of a message.

A consumer may skip the member readings in an `NBIRTH`, because the next `NDATA` carries every member (W32).

## Rollout order

1. Deploy versions of the three consumers that implement W28, W30, and W31.
2. Deploy the Muninn version that implements v3.

- A consumer that does not know `timestamp_origin` takes the time of the read for a source time. Muninn v3 must not run on a broker with such a consumer.
- Consumers that implement v3 also accept v1 and v2 messages, so they can be deployed at any time before Muninn.
- Today a member whose variable has another datatype is left out of the message, and existing gates check that its name is absent (`run-muninn-gate.sh`, case `DROP`, and `run-yggdrasil-spine-gate.sh`, case `d`). With W32 the name is present as a missing metric without a value. These gates change together with Muninn.
- To go back, take Muninn back first. Consumers go back only when no v3 message waits in a queue or in stored input any more.
- An older Muninn does not start with a store that holds a record with `member-absent` or `duplicate-name`, because it does not know the reason. Before going back, let v3 send what the store still owes, stop it, and start the older version with a new store directory. Keep the old directory for a v3 Muninn. The log line `replay sent` only means that the queue of the replay is empty. With store confirmation, also wait until `check-store` lists no unconfirmed record except those that Muninn never sends (W16, W35).

## Contract tests

Producer and consumers share no code. Each side builds its own payloads from this file.

| case | expected |
| --- | --- |
| source timestamp received | that timestamp, no mark |
| read of a member with the declared datatype failed or timed out | `is_null`, a `missing_reason`, the time of the read, marked |
| value and status received, no source timestamp | the value, the time of the read, marked |
| some members marked, some not | the source timestamps of the others do not change; all marked metrics have one timestamp |
| member without a source timestamp because its read failed at birth | `DBIRTH` metric with the substitute time, marked |
| a marked record live and then replayed | same timestamp and same mark |
| members with different timestamps | ascending order in the message |
| two variables with the name of one member, in either order, also when one read failed or one has another datatype | one missing metric with `duplicate-name`, marked; the other members are sent |
| two variables with one name, the second on a later page of the browse | one missing metric with `duplicate-name` |
| two variables with one name, one of them cannot be read | one missing metric with `duplicate-name` |
| browse fails or stays incomplete | no value of the cycle is used; with `--reconnect` every member is missing |
| member without a variable, at birth and later | one missing metric with `member-absent`, marked |
| member with no variable, then two, then one | `member-absent`, `duplicate-name`, then the reading; the name is in every message |
| member with one variable of another datatype | missing, `type-mismatch`, received status and timestamps kept |
| member with one variable whose datatype cannot be read | missing, `read-failed` or `read-timeout` |
| member with one variable of another datatype, and the read of its value fails | missing, `type-mismatch`, marked |
| variable that the definition does not name, also with an unsupported datatype | not read, not sent; the members are sent |
| definition with a datatype that Muninn does not support | refused at start and at a later birth |
| two variables found, then a later page of the browse fails | no value of the cycle is used (W33) |
| definition with two members of the same name | refused at start and at a later birth |
| stored record of an older Muninn with a repeated name | not sent, also not after a confirmation of another record; logged once; a confirmation of it still counts; the other records are sent |
| consumer: live missing metric with `member-absent` or `duplicate-name` | missing; the value before it is not used any more |
| consumer: marked value that would be fresh by its timestamp | the same result as for the value without a timestamp; `vor` refuses it |
| consumer: message with marked and unmarked metrics | the event time comes from the unmarked ones only |
| `forseti` bridge: live message with an unmarked `type-mismatch` metric that has the latest source timestamp | that timestamp is the event time |
| consumer: numbered message that passes W22, with marked metrics only | no event time; its sample number still counts (W21) |
| source timestamp received, no server timestamp | that timestamp, no mark |
| `Bad` status without a value, source timestamp received | missing, that timestamp, no mark |
| server timestamp received, no source timestamp | marked, `ua_server_timestamp` kept |
| one read used for a `DBIRTH` and a `DDATA` | the same substitute time in both |
| slow read, or a clock that goes back | the time taken at the start stays |
| joining device | no mark; W25 to W36 change nothing |
| `NBIRTH` without a device | all members, each once, in time order together with the control metrics |
| `NBIRTH` without a device, a member cannot be read | missing metric, marked |
| consumer: unknown value, another type, or null in `timestamp_origin` | no source timestamp, fault recorded |
| consumer: mark without a timestamp | no source timestamp, fault recorded |
| consumer: `timestamp_origin` twice in one property set, in either order | no source timestamp |
| consumer: properties that cannot be decoded | message refused |
| consumer: marked `DBIRTH`, then a `seq-gap` | the substitute time is not a bound of the gap |
| consumer that keeps current values, live messages: normal value, marked value, normal value for one key | the first value is not used after the second message; the third is used |
| consumer: replayed marked value | the current value is unchanged |
| consumer: marked `DDATA` without any v2 field | not malformed |
| consumer: marked `DDATA` with `sample_stream` but no `sample_seq` | malformed (W22) |
| consumer: same record, each name once, metrics in another order | same result |
| consumer: a record without a timestamp, then the same record marked, and the other way round | no conflict |

## Points to confirm before acceptance

1. The name `timestamp_origin` and the value `muninn-read-start`.
2. One metric for each member in every message (W32), with the new missing reasons `member-absent` and `duplicate-name`, the complete browse (W33), and the refused definition (W34).
3. The start of the read cycle as the substitute time. With `--reconnect`, each numbered record already has it, and `--store` keeps it. The `DBIRTH`, the mode without `--reconnect`, and the single run do not keep it today and must pass it on.

## Limits

- The time of the read comes from Muninn's clock. It can differ from the clock of the OPC UA server. Muninn reads the members one after another, so the substitute time can be much earlier than the read of a late member. It is not an estimate of the time of the value.
- In the recordings of `forseti` (244,883 messages), no metric was without a source timestamp, and no message had its metrics out of order. In 112 messages the metrics had different timestamps. None of these recordings comes from plant equipment.
- No consumer of another vendor was tested with `timestamp_origin`. Such a consumer can take the substitute time for the time of the value.
- v3 alone does not make Muninn conform to all of Sparkplug 3.0. The rules on the session, `bdSeq`, Rebirth, and `DDEATH` are in `q-wire-session.md`. Two recommendations are not followed on purpose: Muninn sends members that did not change (W32), and it sends the datatype in `DATA`.
- W32 loses the value of a member for as long as the server offers two variables with its name. This includes a member that worked before v3 because the other variable had another datatype. To get it back, change the server. Muninn cannot choose by namespace, because the definition does not carry one.
- A member that the equipment never offers is sent as missing in every message, and the `forseti` engine writes a refusal for it in each message that has a source timestamp. Give such equipment a definition without that member.
- An older Muninn read only the first page of a browse and dropped variables with another datatype. A record that it stored can hold the value of the wrong variable without a trace, and v3 cannot tell. If the server may have offered a repeated name, start v3 with a new store.
- W32 sees only variables that the server offers in the same cycle. When only the wrong variable is present and its datatype matches, Muninn sends its value as the member. Only a namespace in the definition can prevent this.
- The JSON bridge publishes a marked value as `LIVE` without `sourceTime`, as it does today for a metric without a timestamp. A subscriber that looks only at `LIVE` uses a value of unknown age.
- A `type-mismatch` metric that was left out before v3 is now sent with its received source timestamp. The `forseti` bridge uses that time for the event time of the message, as for any other received source timestamp.
- The `forseti` engine takes the activity state of a message from its member without checking that this member has a source timestamp. v3 does not change this.
- A consumer that refuses a message it cannot decode can keep an earlier value as current until it sees the gap in `seq`.
- An older Muninn can still send a repeated name. Consumers treat such a message as they did before v3.
