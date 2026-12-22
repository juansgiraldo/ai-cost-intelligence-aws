# Raw Object Registration

This document specifies how an evidence file delivered to Amazon S3 is registered: one record per object version, written to a DynamoDB table when S3 reports that the object was created. It defines the registration record, object identity, the processing states a registration starts in, the route configuration that classifies each object, how repeated and contradictory notifications are handled, the controlled operations that may complete a registration later, the checksum fields, and the contract for the S3 event that triggers registration.

**Status: logic, storage adapters and Lambda functions implemented offline.** The registration logic is in `src/ai_cost_intelligence/ingestion/` and is tested offline against in-memory stand-ins for S3 and DynamoDB. The adapters that read object versions from S3 and keep registrations in DynamoDB are in `src/ai_cost_intelligence/storage/`, tested offline through real boto3 clients whose requests are answered by a stand-in for the HTTP session, and section 6 describes how a conditional update becomes a DynamoDB request. The Lambda function that registers each batch of queued notifications is `src/ai_cost_intelligence/entrypoints/aws_lambda/register_raw_object.py`, over the batch handling in `ingestion/batch.py` (section 8), and the functions an operator invokes to repair a registration or complete its digest are in `operate_registration.py` beside it, over `ingestion/operations.py` (section 6), all tested offline the same way. No AWS resource exists yet, and nothing described here has run on AWS. `docs/implementation-status.md` records what exists. Statements about AWS behaviour rest on AWS documentation, cited under [Sources](#10-sources) and retrieved on 17, 18, 20, 21 and 22 December 2026, and section 9 lists what remains unverified.

## Contents

1. [What Registration Decides](#1-what-registration-decides)
2. [Object Identity](#2-object-identity)
3. [The Registration Record](#3-the-registration-record)
4. [Processing States](#4-processing-states)
5. [Route Configuration](#5-route-configuration)
6. [Repeated Notifications, Conflicts and Holds](#6-repeated-notifications-conflicts-and-holds)
7. [Checksums and Digests](#7-checksums-and-digests)
8. [The Event Contract](#8-the-event-contract)
9. [What Remains Unverified](#9-what-remains-unverified)
10. [Sources](#10-sources)

## 1. What Registration Decides

Evidence lands in a raw bucket with versioning enabled. S3 sends an `Object Created` event to Amazon EventBridge, a rule forwards it to an SQS standard queue, and a handler records that object version in the registry table. Registration decides what arrived, where it is stored, which source and scope it belongs to, which logical batch it joins, and which checksums describe it.

**Arrival is not readiness.** A registration never records that a source is complete, that a batch is ready or that a bill is final, and it never decompresses, parses or reads the records inside an object. The arrival of a CUR 2.0 manifest does not mark its export execution complete, and the last hourly Bedrock log file of a day does not close that day. Readiness and completeness are decided by the batch processing that selects registered objects, per source, under the same rule the local workflow applies: a relevant record that cannot be read makes its source incomplete.

**Nothing disappears silently.** Every valid event for a configured bucket ends as a registration in one of three states (section 4), including objects that could not be read or classified. An event that cannot identify an object version is not registered, and fails visibly instead (section 8).

**What stays unchanged.** Registration adds no field to the canonical records, the parsers, the reports or the run manifest. `RawLineage` already carries `raw_batch_id`, `raw_object_uri`, `raw_object_version` and `ingested_at`, so lineage can be built from a registration without a contract change.

## 2. Object Identity

An object version is identified by its bucket, key and version id, and by nothing else. `object_id` is `stable_id("raw-object", bucket=…, key=…, version_id=…)`, the same versioned, namespaced SHA-256 identity used for usage and billing records. Bucket, key and version id are also stored as plain attributes, so the identity can be recomputed and checked. The key in the identity is `detail.object.key` exactly as delivered (section 8), and the stored bucket, key and version id are also the only location any read of the version uses.

- **Repeated notifications register once.** Every notification of the same version yields the same `object_id`. The event id, the request id and the sequencer are not part of identity, so a redelivered or duplicated event finds the existing registration.
- **New versions are new arrivals.** Overwriting a key creates a new version id, and therefore a new registration. CUR refreshes and corrected files depend on this. Two versions with identical bytes are two arrivals that share a `content_sha256`; what that means is decided after registration.
- **What is never identity.** An event id identifies one notification and changes between redeliveries. A content hash alone would merge different deliveries of identical bytes. An ETag is neither unique nor, in general, a digest of the content (section 7).
- **Versioning is required.** The raw buckets have versioning enabled from creation, and it is never suspended. An event without a version id, or with the literal version `null`, cannot be identified and is not registered (section 8). S3's classic notification structure documents the version id as "null or not present if the bucket isn't versioning-enabled", so either value means the bucket is misconfigured.
- **Identity never changes.** `object_id`, `bucket`, `key` and `version_id` are written once, by the registration write. No later operation writes them: not a duplicate, a conflict, a controlled repair or a digest completion (section 6).

## 3. The Registration Record

A registration is one DynamoDB item per object version, with schema `raw-object-registration/v1`. Each field has one source of truth: S3-observed facts come from the event and from a version-specific `HeadObject`, computed facts from reading the version's bytes, classification from the route configuration (never from the event's own claims), and lifecycle fields from the registry.

**Absent values are omitted, never null or empty.** A value that is unknown or does not apply is left out of the item, and a companion `<field>_reason` attribute names why. No attribute is ever written with DynamoDB's NULL type or as an empty string. DynamoDB leaves an item out of a secondary index when the index key attribute is absent, so an unbatched registration is simply absent from the batch index, and a condition can treat "unknown" as `attribute_not_exists`.

| Field | Meaning | Source |
| --- | --- | --- |
| `object_id` | Partition key: the identity of the object version (section 2). | Derived from `bucket`, `key` and `version_id`. |
| `schema` | `raw-object-registration/v1`. | Constant. |
| `bucket`, `key`, `version_id` | The identity's inputs, and the only location registration, repair and digest completion read: the bucket, the key exactly as delivered, and the version. Written once and never changed. | Event `detail.bucket.name`, `detail.object.key` (used unchanged, section 8) and `detail.object.version-id`. |
| `bucket_owner_account` | The account that owns the bucket. | Event `account`, which must equal the bucket's configured owner (section 5). |
| `requester`, `create_reason` | The writer's account or service principal, and the API that created the object. Informational only. | Event `detail.requester` and `detail.reason`. |
| `event_version`, `event_time`, `sequencer` | The event schema version, S3's event time and the per-key ordering token, from the first registered event. | Event `detail.event-version`, `time` and `detail.object.sequencer`. |
| `size`, `s3_etag`, `s3_last_modified` | Byte size, ETag and last-modified time, with `facts_source` set to `head` or `event`. | `HeadObject` `ContentLength`, `ETag` and `LastModified`; the event's `size` and `etag` when the version could not be read. |
| `s3_checksum` | `{algorithm, type, value, provenance}`, or omitted with `s3_checksum_reason`: `not_reported`, `incomplete_checksum`, `unsupported_checksum` or `ambiguous_checksum`. | `HeadObject` with checksum mode enabled (section 7). |
| `content_sha256`, `digest_state` | The SHA-256 of the stored bytes, and `verified` or `deferred` (with `digest_reason`). | Computed by the handler (section 7). |
| `s3_checksum_agreement` | `match`, `mismatch` or `not_comparable`; omitted with reason `digest_deferred` while the digest is deferred. | Computed with the digest (section 7). |
| `route_id`, `source_profile`, `object_role` | The route that matched, the delivered profile the object feeds, and the object's role within it. | Route configuration (section 5). |
| `scope_kind`, `scope_value`, `scope_basis` | What the evidence describes (`usage_account`, `payer_account` or `gateway_namespace`), its value, and how it was established. | Route configuration (section 5). |
| `batch_key` | The logical batch, and the key of the `by_batch` index. Omitted with `batch_key_reason` when unknown. | The route's layout (section 5). |
| `routes_digest`, `handler_version` | The SHA-256 of the route configuration in force, and the package version. | Packaged configuration and package metadata. |
| `discovered_at` | When this version was first registered, in ISO-8601 UTC. Never overwritten. | The handler's clock. |
| `processing_state`, `state_reason`, `state_version` | The lifecycle state, its reason, and a counter incremented by every state change. | Registry (section 4). |
| `review_hold` | `false` at registration, unless the registration's own checksum comparison found a mismatch. Registration only ever changes it from `false` to `true`. | Registry (section 6). |
| `conflicts`, `conflict_count`, `conflicts_overflow` | A map of distinct conflicts keyed by fingerprint, at most ten; the number of entries in it; and whether a further distinct conflict arrived when it was full. Written at registration as an empty map, `0` and `false`, unless the registration's own checksum mismatch is already recorded in it. | Registry (section 6). |
| `repairs` | A map of applied repairs and digest completions keyed by operation id. Written as an empty map at registration. | Registry (section 6). |
| `duplicate_notifications`, `last_notified_at` | A redelivery counter and time. Operational telemetry, not an exact delivery count. | Registry (section 6). |

**Index.** One sparse global secondary index, `by_batch`, keyed by `batch_key` and `object_id`, lists a batch's members. A registration without a `batch_key` is absent from it by design.

**Times.** `discovered_at`, `event_time` and `s3_last_modified` are operational times. None is part of identity, and none enters any financial comparison.

## 4. Processing States

Registration sets one of three states, and no other.

| State | When | What may happen next |
| --- | --- | --- |
| `registered` | The version was read, a route matched and its scope is known. | It is the only state batch processing may claim, and only for a recognized role. |
| `unrouted` | No route matched, or the matching route could not establish the scope. | It waits for a person, never for batch processing. |
| `unreadable` | The event was valid, but the version could not be read: S3 reports the version missing (`version_not_found`), or the key as delivered was not found (`key_not_found`). Its S3 facts come from the event, with `facts_source: event`. | Only controlled repair (section 6) can move it on. |

A missing batch alone leaves a registration `registered`: what an unbatched object means is decided by batch processing, not by registration.

**An `unrecognized_object` is registered but never processed automatically.** An object whose key falls outside its route's documented layout (section 5) is read, scoped and registered like any other, so it is recorded rather than hidden, and when its scope is known its state is `registered`. Its role says that no delivered parser accepts it, so no batch processing claims it: the claim condition excludes the role, and the object has no batch. It waits for a person, as an `unrouted` object does, until its layout is documented and a reviewed change classifies it.

**The claim condition.** Registration does not claim anything, but it defines the condition every later claim must meet, so that its holds and digests are respected. A claim is a conditional update requiring `processing_state = registered`, the `state_version` the claimant read, `review_hold = false`, `digest_state = verified` and an `object_role` other than `unrecognized_object`. It sets the next state, increments `state_version` and records the claim. A hold can be set after a claim succeeds, because recording a conflict does not look at the state, so the operation that commits a claim's results must again require `review_hold = false`, together with the state and `state_version` the claim set. Requiring the claimed state means no commit can move an unclaimed `registered` item straight to a later state, even when it supplies the item's current `state_version`, and a claimed state is never one of the three states registration sets. DynamoDB serializes writes to one item, so either the hold or the commit comes first, and both orders end safely: a hold that lands mid-processing stops the results from being committed.

## 5. Route Configuration

The event says which bucket and key changed, but it is not trusted to classify evidence: whoever writes an object chooses its key, so a key can name any account or period. Classification comes from a route configuration, `registration-routes/v1`, a JSON document reviewed in the repository, packaged with the handler and recorded by its SHA-256 (`routes_digest`) in every registration.

```json
{
  "schema": "registration-routes/v1",
  "buckets": [
    {"name": "example-evidence-bucket", "owner_account": "111122223333"},
    {"name": "example-cur-bucket", "owner_account": "111122223333"}
  ],
  "routes": [
    {
      "route_id": "bedrock-invocation-logs",
      "bucket": "example-evidence-bucket",
      "key_prefix": "bedrock/",
      "source_profile": "bedrock-model-invocation-log/1.0",
      "layout": "bedrock-invocation-logs",
      "scope": {"kind": "usage_account", "allowed_accounts": ["111122223333"]}
    },
    {
      "route_id": "cur-bedrock",
      "bucket": "example-cur-bucket",
      "key_prefix": "cur/ai-cost-export/",
      "source_profile": "aws-cur2-bedrock/2026-11",
      "layout": "cur2-create-new",
      "export_name": "ai-cost-export",
      "scope": {"kind": "payer_account", "account": "444455556666"}
    },
    {
      "route_id": "gateway-payloads",
      "bucket": "example-evidence-bucket",
      "key_prefix": "gateway/",
      "source_profile": "litellm-standard-logging-payload/1.111.1",
      "layout": "unbatched",
      "scope": {"kind": "gateway_namespace", "namespace": "gateway-production"}
    }
  ]
}
```

**Fields.**

- `buckets` lists every raw bucket and its owner account. An event for a bucket not listed here is not this deployment's evidence (section 8).
- A route names a unique `route_id`, a listed `bucket`, a literal `key_prefix`, one of the three delivered `source_profile` identifiers, a `layout` that gives each object its role and batch, and a `scope`. A key matches a route when it starts with the route's `key_prefix` in the route's bucket.
- `layout` must suit the profile: `bedrock-invocation-logs` for the Bedrock profile, `cur2-create-new` (with `export_name`) for the CUR profile, and `unbatched` for the LiteLLM profile.
- `scope.kind` must suit the profile: `usage_account` with `allowed_accounts` for Bedrock, `payer_account` with `account` for CUR, and `gateway_namespace` with `namespace` for LiteLLM.

**Loading refuses** a document that could be read two ways: one in which any object, at any depth, repeats a key, since the standard JSON reader would silently keep the last value, or that holds a number that is not finite, whether written as `NaN` or `Infinity` or overflowing as a float, such as `1e999`. Such a refusal names only the kind of problem, never a value from the document. Loading also refuses a configuration with another schema, a duplicate `route_id` or bucket, a route on an unlisted bucket, a `key_prefix` that is empty or does not end in `/`, two prefixes in one bucket where one starts with the other, an unknown profile, a layout or scope kind that does not suit its profile, or an account id that is not twelve digits. A key therefore matches at most one route, and a prefix such as `logs/` never matches `logs2/`.

**Bedrock invocation logs: the usage account.** Bedrock delivers log files under `{prefix}/AWSLogs/{account}/BedrockModelInvocationLogs/`, to a bucket in the same account and Region as the logging configuration. Below that folder, AWS's sample delivery is partitioned by Region and hour, `{region}/{YYYY}/{MM}/{DD}/{HH}/`, but the logging page does not document that partition. Relative to the route's prefix:

| Key | Role | Scope | Batch |
| --- | --- | --- | --- |
| `AWSLogs/{account}/BedrockModelInvocationLogs/{region}/{YYYY}/{MM}/{DD}/{HH}/{file}.json.gz` | `invocation_log` | `usage_account` = `{account}`, basis `key_segment_allowed`, when `{account}` is in `allowed_accounts` | `{route_id}/{account}/{region}/{YYYY-MM-DD}` |
| Any other key under `AWSLogs/{account}/BedrockModelInvocationLogs/` | `unrecognized_object` | As above | Omitted, `layout_not_recognized` |
| A key without that account folder | `unrecognized_object` | Omitted, `account_segment_missing` | Omitted, `layout_not_recognized` |

An account not in `allowed_accounts` gives scope reason `account_not_allowed`. Either scope reason makes the object `unrouted`. That the account in the path is the invoking account is an inference: the documentation does not state it, so the parser still checks each record's `accountId` against the scenario's scope. Bedrock also uploads request and response bodies larger than 100 KB, and binary data, as separate objects "under the data prefix", without documenting that prefix; such objects are `unrecognized_object`, registered but never processed automatically (section 4), until that prefix is documented or observed.

**CUR 2.0 exports: the payer account, never the usage account.** An export is defined in, and delivered by, one known account, so the route fixes the scope as `payer_account`, basis `configured`. Usage accounts are row facts, which the delivered CUR parser checks row by row against the scenario's source account, separately from the payer account. A registration never records a usage account for a CUR object, and the payer account never stands in for one. Automatic batching needs the "create new" export mode, in which every execution is kept under its own folder, matching the delivered profile's rule that one execution is one revision. The route's `key_prefix` is `{prefix}/{export-name}/`, and relative to it:

| Key | Role | Batch |
| --- | --- | --- |
| `data/BILLING_PERIOD=YYYY-MM/{timestamp}-{execution-id}/{file}` | `data_file` | `{route_id}/{export_name}/BILLING_PERIOD=YYYY-MM/{timestamp}-{execution-id}` |
| `metadata/BILLING_PERIOD=YYYY-MM/{timestamp}-{execution-id}/{manifest}` | `execution_manifest` | The same batch as its execution's data files |
| `metadata/BILLING_PERIOD=YYYY-MM/{manifest}` | `latest_manifest_pointer` | Omitted, `latest_manifest_pointer` |
| `data/BILLING_PERIOD=YYYY-MM/{file}` | `data_file` | Omitted, `overwrite_mode_unsupported` |
| Any other key | `unrecognized_object` | Omitted, `layout_not_recognized` |

An execution folder is `{timestamp}-{execution-id}`. The delivery page describes the timestamp only as "the date and time when the export was executed" and the execution id only as "the unique ID assigned to the execution", with no format for either. Registration recognizes the timestamp in the form the delivered CUR profile already reads, `YYYYMMDDTHHMMSSZ`, and requires it to be a real UTC date and time, followed by a hyphen and a non-empty execution id; it places no further restriction on the id. A key under any other folder name, such as `tmp`, a malformed timestamp or a missing id, is `unrecognized_object`, without a batch, so it is never claimed (section 4) and waits for review rather than joining a batch it may not belong to.

`{manifest}` is `{export_name}-Manifest.json` or `Manifest.json`: the delivery page names the file both ways, so either is accepted until that is settled. In "create new" mode the manifest directly under the partition folder is overwritten on every refresh and always describes the latest one; in "overwrite" mode it is the only manifest. Either way it belongs to no single execution, so it forms no batch.

**LiteLLM gateway payloads: a gateway namespace.** The scope is `gateway_namespace`, basis `configured`. LiteLLM has no AWS-native delivery path, and the layout of delivered gateway payloads is not yet defined, so the `unbatched` layout gives role `gateway_payload` and no batch, with reason `no_batch_rule`.

**Unknown values are never guessed.** A value the configuration cannot establish is omitted with its reason, never filled from the event. No matching route, or an unknown scope, makes the object `unrouted`, with `route_id` omitted and reason `no_route` in the first case. A missing batch alone leaves it `registered`.

**Bucket owner versus evidence scope.** `bucket_owner_account` says only who owns the bucket. It can differ from every scope value, for example when a log-archive account owns the raw buckets. It is recorded separately and is never used as a scope.

## 6. Repeated Notifications, Conflicts and Holds

Every write is a single-item conditional operation, so registration needs no lock and no multi-item transaction.

**The registration write.** The handler builds the candidate item with its state, `state_version` 0, `review_hold` false, an empty `conflicts` map with `conflict_count` 0 and `conflicts_overflow` false, an empty `repairs` map, and `discovered_at`. When the handler's own checksum comparison found a mismatch (section 7), the candidate instead carries that conflict in its map, with `conflict_count` 1 and `review_hold` true. The mismatch is therefore part of the item from the first write: no claim can see the version without its hold, and no failure after the write can lose the mismatch, because a retry finds an item that already records it. It writes the item with `PutItem` on the condition `attribute_not_exists(object_id)`, asking for the existing item back when the condition fails (`ReturnValuesOnConditionCheckFailure: ALL_OLD`).

- **Concurrent registrations.** Two handlers registering the same version at once both attempt the conditional write. DynamoDB applies one; the other receives the winner's item, finds no contradiction and records a duplicate, unless it found a checksum mismatch of its own (below). There is one item, with the winner's `discovered_at`.
- **A lost response.** If a write succeeded but its response was lost, the retry's condition fails against the handler's own earlier item, which agrees with it. The outcome is `already_registered`, which the handler treats as success.
- **Duplicates.** A repeated notification adds one to `duplicate_notifications` and sets `last_notified_at`, and changes nothing else. The counter is telemetry: a retried update can count twice and a notification lost upstream is never counted, so no decision, condition or report reads it.

**Unknown versus contradictory.** When the item already exists, the candidate's facts are compared with the stored ones field by field. Known and equal is agreement. Known and different is a contradiction, and so a conflict. Unknown on either side is never a conflict: an omitted field, an event-sourced fact compared with nothing, a deferred digest and an unreported S3 checksum are unknown, not different. The compared facts are bucket, key, version id, size, ETag, the S3 checksum, `content_sha256`, and the classification (route, profile, role, scope and batch). A classification that differs from the stored one, for example after the routes changed, is a contradiction; a changed `routes_digest` alone is not. Operational and lifecycle fields are never compared. A repeated notification never writes a newly known value over an omitted one.

**A mismatch found by a candidate whose write failed.** A candidate that hashed the version and found that its digest disagrees with a comparable S3 checksum (section 7) has found a fact about the stored bytes, not about the registration it lost to. When its conditional write fails, that finding is not discarded as a duplicate, even when no stored field contradicts it because the existing item's digest is deferred or its checksum agreement unknown. The handler records the mismatch as a conflict through the conditional conflict operation below, with the mismatch's own fingerprint, which sets the hold, or sets `conflicts_overflow` and the hold when the map is full. That operation writes only the conflict fields and the hold: it preserves the identity, `discovered_at`, `processing_state`, `state_version` and the stored digest fields, and it never writes the candidate's digest over a deferred one, which only digest completion fills in. The fingerprint is the same one the registration write and digest completion use for that mismatch, so a retry, a redelivery, or a winner that had already recorded the same mismatch leaves a single entry.

**An ambiguous checksum report.** A version has one checksum, so a `HeadObject` that reports more than one value contradicts itself (section 7). Whichever operation reads such a report, registration, a repeated notification, repair or digest completion, records it as a conflict on `s3_checksum` whose stored value is empty and whose observed value lists every reported algorithm and value with the reported type, and sets the hold. Its fingerprint depends only on the report, so every operation that reads the same report records it once. Registration and repair carry it in the write that applies them, and a repeated notification and digest completion record it like any other finding, so the version is never claimable while the report stands unreviewed.

**Recording a conflict.** Each contradiction is fingerprinted by the SHA-256 of the field names and both values. One conditional update adds it to `conflicts`, sets `review_hold` and adds one to `conflict_count`, on the condition that the item exists, that the fingerprint is not yet recorded and that the map holds fewer than ten entries. If the fingerprint is already present, the conflict was recorded before and nothing more is written, so recording is idempotent. If the map is full, a second conditional update sets `review_hold` and `conflicts_overflow` to `true` instead. An operation that finds several conflicts at once records them in one such update, adding the new fingerprints that fit and setting `conflicts_overflow` for any that do not, so a lost response leaves all of them recorded or none. Both are fixed values, so repeating that update changes nothing: a contradiction delivered again after the map filled, or recorded again after a lost response, leaves the item exactly as the first attempt did. The map therefore never exceeds ten entries, `conflict_count` always equals the number of entries, and the hold is set in every case. How many further distinct contradictions arrived after the map filled is not counted, because counting them exactly would require keeping their fingerprints; `conflicts_overflow` says only that at least one did. The notification is then acknowledged, because a retry cannot resolve a contradiction.

**Holds.** A hold is set by any conflict, any checksum mismatch, any report of more than one checksum and any repair that finds a contradiction. Registration never releases one: releasing a hold is a reviewed manual action outside registration.

**Discovery time and advanced state are preserved.** No operation writes `discovered_at` after the registration write. No operation other than the controlled repair of an `unreadable` registration writes `processing_state`, `state_version` or any fact field, except that digest completion fills in the digest fields and an S3 checksum first reported after registration. A late notification for a version that has already been claimed or processed leaves its state as it is.

**Controlled repair of an `unreadable` registration.** Repair reads the version again at exactly the stored bucket, key and version id, and nowhere else, so it can never change which object a registration describes. Because S3 reads are strongly consistent, a `version_not_found` or `key_not_found` registration normally stays unreadable, and repairing it simply fails; repair exists so that re-checking a registration is conditional, recorded and unable to change its identity. It does not correct a key encoding (section 8). Repair is a separate operation, invoked by an operator with an `object_id`, a reason and an operation id, never by a notification, so a redelivered event cannot change state. It reads the item and its `state_version`, and first recomputes `object_id` from the stored `bucket`, `key` and `version_id`, refusing an item where they disagree. It then reads the stored bucket, key and version id again, computes the digest under the same bounds as registration and compares the new facts with every stored fact, event-sourced ones included.

- **Agreement:** one conditional update writes the head-sourced facts, the digest and the classification, sets the state to `registered` or `unrouted`, increments `state_version` and records the operation in `repairs`. Its condition requires `processing_state = unreadable`, the `state_version` read, no hold, and an operation id not yet in `repairs`. A checksum mismatch found by the repair is recorded by this same update, as at registration, so the item never leaves `unreadable` without its hold.
- **Contradiction:** a conflict is recorded and the hold set; the state stays `unreadable`.
- **The read fails again:** nothing changes.
- **Another operation applies first:** when the update's condition fails because a concurrent repair applied, or the state, `state_version` or hold changed, the repair has still read the version. It compares what it observed with the item as it now stands and records each contradiction, and any checksum mismatch it computed, through the conflict operation, which sets the hold and writes nothing else: the winner's identity, `discovered_at`, state and digest stay as they are. A failure caused only by a concurrent change to the conflict map is retried against the map as it stands.

The operation id prevents the same operation from applying twice, not the recording of evidence. A retry of an operation already recorded in `repairs` returns at once, without reading the version. A run that read the version and then found its own operation id already applied, by a concurrent run of the same operation, still compares what it read with what was applied, and records any difference.

Repair never writes `object_id`, `bucket`, `key`, `version_id` or `discovered_at`, and nothing outside the `unreadable` state can be repaired.

**Completing a deferred digest.** For a `registered` item whose digest is `deferred`, digest completion reads the stored bucket, key and version id and computes its SHA-256 without the registration bounds, together with the S3 checksum when that is comparable (section 7). One conditional update writes `content_sha256`, sets `digest_state` to `verified`, writes `s3_checksum_agreement` and records the operation in `repairs`, on the condition that the digest is still deferred and absent and the operation id is new. When registration recorded no S3 checksum (`s3_checksum_reason: not_reported`) and the completion's own `HeadObject` now reports one, that checksum is evidence too: the same update records it as `s3_checksum`, with provenance `s3:HeadObject`, removes the reason, and marks the operation's entry in `repairs` with `s3_checksum_recorded: true`, on the further condition that `s3_checksum` is still absent. The digest is compared with it as with any reported checksum, so a comparable one gives `match` or `mismatch` and any other `not_comparable`. A size, ETag or reported checksum that differs from the recorded one is a contradiction: it is recorded as a conflict with the hold, together with an ambiguous checksum report read in the same `HeadObject`, by one conflict update, and nothing is hashed or written. When the checksums disagree, the same update also records the mismatch as a conflict and sets the hold, so a digest never becomes `verified` without the hold its mismatch requires. The update is chosen from the item the operation read and is conditional on it: it adds the conflict while the map has room, sets `conflicts_overflow` when the map is full, and leaves the conflicts as they are when the same mismatch is already recorded, for example by a candidate whose registration write failed. An incomplete read writes nothing, the newly reported checksum included. A completion that loses its update to a concurrent completion keeps what it found, as a losing repair does: it compares its facts, digest and any newly reported checksum with the item as it now stands, and records each contradiction and any mismatch it computed through the conflict operation, without writing its digest or checksum over the winner's. Digest completion never changes `processing_state`, `state_version` or the identity fields.

**Requesting a repair or a digest completion.** Two Lambda functions in `entrypoints/aws_lambda/operate_registration.py` run these operations, over the request handling in `ingestion/operations.py`, and nothing but an operator invokes them: no queue or rule is their event source, so no notification can run either. `repair` takes a JSON object with exactly `object_id`, `operation_id` and `reason`, and `complete_digest` one with exactly `object_id` and `operation_id`; digest completion records no reason, so a request that gives it one is refused rather than having its reason dropped. The `object_id` is the registration's identity, 64 lowercase hexadecimal characters, so an operation never runs on a bucket, key or version named in a request. The `operation_id` is 1 to 128 letters, digits, `.`, `_`, `:` and `-`, starting with a letter or digit. The reason is one line of at most 1,000 characters without control characters, and the repair records it in its entry in `repairs` exactly as given. The function answers with what became of the request:

- **`invalid_request`**, with a code naming the rule broken, such as `missing_reason`, `invalid_object_id` or `unexpected_field`, when the request is not exactly its fields, each well formed. Nothing is read.
- **`refused`**, with the operation's reason, when the operation does not apply to the registration: it does not exist (`not_registered`), its identity fields do not recompute to its `object_id` (`identity_mismatch`), its owner is unknown, or its state, hold or digest are not the ones the operation needs (`not_unreadable`, `held`, `not_registered_state`, `digest_not_deferred`). The item was read and nothing was written.
- **The operation's outcome** otherwise: `repaired`, `completed`, `already_applied`, `already_completed`, `contradiction`, `read_failed_again` or `not_applied`, with the operation's reason and what became of each conflict it recorded.
- **`failed`**, by the failure's reason and the error's type, as for a message (section 8), and **`not_started`** when less than the start margin remains. These two are the answers after which the request should be sent again, unchanged. The operation id keeps an operation from applying twice, so a request that failed after its update applied, or whose answer was lost, is then answered `already_applied` without the version being read. A new operation id is a new operation.

The answer is returned, not raised, so the functions are meant to be invoked synchronously, and the same record is logged as `registration_operation` (section 8). It holds the operation, the outcome, the object and operation ids, the reason code, the conflict outcomes and an error's type, never the operator's reason, a bucket, key or version, any byte of the object or the text of an error. A configuration that cannot be read fails the invocation before the request is read, as it does for registration. A repair hashes under registration's bounds; digest completion hashes without them, so only its function's timeout bounds it, and a completion that the timeout ends has written nothing and can be sent again.

**How a conditional update reaches DynamoDB.** Each registry operation is one single-item request: the registration write is a `PutItem` conditional on `attribute_not_exists(object_id)`, a read is a strongly consistent `GetItem`, and every other write is one `UpdateItem`, each with `ReturnValuesOnConditionCheckFailure: ALL_OLD`, so a failed condition returns the item as it stood without a second read. A failed registration write that does not return the existing item fails the notification so that it is retried; the item is not read separately, because a later read could show another operation's write instead of what the registration write failed against. `UpdateItem` "adds a new item to the table if it does not already exist", so every update's condition starts with `attribute_exists(object_id)`, and a failure that returns no item means the item is missing. DynamoDB documents what `=` and `<>` mean but not how they treat values of different types or a missing attribute, nor what `size` returns for anything but a string, binary value, set, list or map. Each condition is therefore written so its result never depends on those cases: an equality first requires the attribute to have the value's type (`attribute_type(a, :type) AND a = :value`), an inequality holds when the attribute exists and differs in type or value, an entry or size condition first requires the attribute to be a map, and every attribute name and map key, operation ids included, is an expression attribute name. The in-memory registry refuses what DynamoDB refuses (an empty attribute name or map key, text that is not valid Unicode, a number beyond 38 digits, an entry set in an attribute that is not a map, a number added to one that is not a number), and also any empty string, which DynamoDB accepts outside a key but this design never stores (section 3) and stores items as a serialized store does, so registration tested against it behaves the same on DynamoDB. Every registration test also runs with its writes translated into DynamoDB requests and evaluated by a reference built from the documentation. The clients retry throttling and failed connections, each request at most twice in all; a retried request whose first attempt was applied finds the item that attempt wrote, which every operation above already treats as an earlier, agreeing write.

## 7. Checksums and Digests

Three different values are kept apart, each in its own field with its own provenance.

**ETag (`s3_etag`): not a checksum.** The S3 API reference states that an ETag "may or may not be an MD5 digest of the object data", depending on how the object was created and encrypted. It is not one for objects encrypted with SSE-KMS or SSE-C, nor for any object created by a multipart upload, whatever its encryption; AWS's multipart example shows such an ETag, ending in `-9`. The ETag is stored as an opaque value, used only to compare the event with `HeadObject`, and never used for integrity or identity.

**S3 checksum (`s3_checksum`): reported, not verified.** `HeadObject` with the version id, the expected bucket owner and checksum mode enabled returns the stored checksum and its type, `FULL_OBJECT` or `COMPOSITE`. The pinned AWS SDK parses ten algorithms from the response: CRC32, CRC32C, CRC64NVME, SHA-1, SHA-256, SHA-512, MD5, XXHash64, XXHash3 and XXHash128. It leaves any other `x-amz-checksum-*` header out of its parsed fields and keeps it only among the raw response headers, so registration reads those headers as well: every `x-amz-checksum-*` header is a reported value, named by the algorithm after the prefix, except three that are metadata, not values: `x-amz-checksum-type`, and `x-amz-checksum-mode` and `x-amz-checksum-algorithm`, which name request settings. A value both parsed and in its header counts once. A header and a parsed field that give one algorithm different values leave the read unavailable. When S3 reports exactly one value of one of these with a known type, the algorithm, the type and the value are recorded verbatim, with provenance `s3:HeadObject`, whatever the algorithm. CRC64NVME is S3's default when the writer supplies no checksum. A composite checksum is computed from part checksums, so it is not a digest of the whole content and is never compared with one. Anything else is kept apart and never guessed, and `s3_checksum` is omitted with a reason that says which case it is:

- **`not_reported`:** no checksum value and no type. Nothing is known about the checksum.
- **`incomplete_checksum`:** a value without a type, or a type without a value. Without the type, a value cannot be known to describe the whole object, so it is not compared.
- **`unsupported_checksum`:** one value of an algorithm, or with a type, that registration does not know, such as an algorithm added after the pinned SDK, which reaches registration only as a raw header, or a type the SDK passes on unchecked. Such a value never disappears: alone it is unsupported, and beside another value it makes the report ambiguous.
- **`ambiguous_checksum`:** more than one value at once. A version has one checksum, so the report contradicts itself, and no value in it is recorded as the checksum or compared: one could be wrong and the other right, and choosing would hide a mismatch. It is recorded as a conflict that sets the hold, with every value kept (section 6), in every operation that reads it.

The first three leave the registration claimable: nothing comparable is known, so nothing is contradicted. Their values are not kept, only the reason. A digest completion that reads an incomplete, unsupported or ambiguous report notes its reason as `observed_checksum_reason` in its own entry in `repairs`, and leaves the reason registration recorded as it is. A checksum once recorded is never replaced or removed: a later `HeadObject` that reports none, an incomplete or unsupported one, or an ambiguous one changes nothing recorded, and an ambiguous one sets the hold. If a later `HeadObject` during digest completion reports a checksum where none was recorded, completion records it (section 6).

**Content digest (`content_sha256`): computed, within bounds.** The handler streams the exact version with a version-specific `GetObject` in 1 MiB chunks, without buffering the whole object or writing it to disk, and computes SHA-256 over the stored bytes without decompressing them. That is the same algorithm and byte basis as the run manifest's input digests. Provenance is `computed:sha256:stored-bytes`.

- **Complete reads only.** The handler counts the bytes it hashes, and accepts the digest only if the stream ends exactly at `HeadObject`'s `ContentLength`. A stream that ends early or runs past it is an incomplete read: the notification fails and is retried, and nothing is recorded from it.
- **Size bound.** Objects larger than 64 MiB are not read at registration. Their digest is `deferred` with reason `exceeds_digest_limit`, and they wait for digest completion before they can be claimed.
- **Time bound.** Before opening the stream, and again before every chunk, the first included, the handler checks the time left in its invocation against a configured safety margin of 60 seconds; opening the stream can itself use up the margin. When the margin is reached it stops hashing, closes the stream and registers the digest as `deferred` with reason `time_budget_exhausted`, so the registration itself is never lost to a timeout. The margin is cooperative: it is checked between reads and cannot interrupt a call that is already blocked, such as a slow `GetObject` or chunk read. Bounding those calls is the job of the S3 client's own connect and read timeouts and of the function timeout, which belong to the AWS adapter and its infrastructure, not to registration. The adapters' clients are set so that, as modeled from their timeouts and the AWS SDK's retry rules, the longest registration can block after the last check that passes fits within the margin: opening the stream (two attempts of 2 + 5 seconds and one retry delay, 20 seconds) or reading one chunk (5 seconds), then two registry writes (each two attempts of 2 + 4 seconds and one retry delay, 18 seconds), 56 seconds in all. Each retry delay is counted at its longest, the SDK's backoff plus the five seconds more it allows when S3 or DynamoDB asks it to wait with `x-amz-retry-after`. Two writes cover the conditional registration write and the update that records a duplicate or the notification's conflicts. A path that needs more, such as recording conflicts again after another operation changed the conflict map, or a repair that loses its update and then records its findings, can take longer. This is a modeled allowance, not a wall-clock guarantee: a read timeout bounds each wait for data, not a whole response, name resolution is not bounded by the connect timeout, and time outside the SDK is not counted. The function timeout is the only hard bound; when it ends an invocation, the notification is retried, and every write tolerates its own earlier application. Digest completion hashes without the margin, so only its function timeout bounds it.
- **No partial digests.** An unfinished read discards its hash state. No partial digest, intermediate state or resume offset is ever stored, and digest completion always hashes the version again from its first byte.

**Agreement with S3.** When the S3 checksum is `FULL_OBJECT` and its algorithm is SHA-256, SHA-1 or CRC32, which the standard library can compute, the handler computes it on the same pass and records `s3_checksum_agreement` as `match` or `mismatch`. Otherwise, including every other recorded algorithm and every case where no checksum is recorded, it records `not_comparable`; registration computes no other algorithm. A deferred digest leaves nothing to compare, so the field is omitted with reason `digest_deferred` until digest completion computes both values. A mismatch records a conflict and sets the hold. A stored digest is always written together with its mismatch: by the registration write when the digest is computed at registration, by a repair's update, or by the completing update when it is completed later (section 6). A candidate whose registration write failed records its mismatch through the conflict operation instead, because the existing item, not the candidate, is what is kept. Every one of these uses one fingerprint for a given mismatch, computed from the field name `s3_checksum`, the reported value and the computed value, so the same mismatch is recorded once however many operations find it. A digest is never stored without the outcome of its comparison.

## 8. The Event Contract

**The documented event.** S3 documents the `Object Created` event it sends to EventBridge with two examples: an object created by `PutObject`, and one created by `CompleteMultipartUpload`. Both are committed unchanged under `tests/fixtures/source-samples/s3-eventbridge/`, with their provenance. The fields registration uses are:

| Field | Meaning (S3 documentation) | Use |
| --- | --- | --- |
| `source`, `detail-type` | `aws.s3` and `Object Created`. | Required. |
| `account` | "The 12-digit AWS account ID of the bucket owner." | Must equal the bucket's configured owner. |
| `resources` | The bucket's ARN. | Must contain the bucket's ARN. |
| `time` | The time the event occurred. | Recorded as `event_time`. |
| `detail.event-version` | The event schema version, `major.minor`. | The version rule below. |
| `detail.bucket.name` | The bucket. | Required; must be a configured bucket. |
| `detail.object.key` | The object key. | Required; used unchanged. |
| `detail.object.version-id` | The object version. | Required; not `null`. |
| `detail.object.size`, `detail.object.etag`, `detail.object.sequencer` | Size, ETag and ordering token. | Recorded when present. |
| `detail.requester`, `detail.reason` | "AWS account ID or AWS service principal of requester", and the creating API: `PutObject`, `POST Object`, `CopyObject` or `CompleteMultipartUpload`. | Recorded when present. Every documented reason is accepted. |

**The schema version rule.** S3 increments the major version for a change that is not backward compatible, and the minor version for one that adds fields or event types, and recommends "an equal-to comparison on the major version number" together with "a greater-than-or-equal-to comparison on the minor version" to ensure the expected fields are present. S3 publishes no version history, so no field registration needs can be tied to a particular minor version; every current example shows `1.3`, while the field's own definition gives `1.1` as its example. Registration therefore requires major version `1`, accepts any minor version, and checks directly that each field it needs is present, which is the purpose S3 gives the minor comparison. A malformed version, or a major version other than `1`, fails with reason `unsupported_event_version`. A missing required field fails with its own reason whatever the version: `missing_bucket`, `missing_key` or `missing_version_id`. Optional fields are recorded when present and otherwise omitted with a reason. Unknown fields, such as the bucket's `aws-generated-tags` and the `multipart-upload-event-data` block in the examples, are ignored. The top-level `version` is an EventBridge envelope field that S3 says "is not used for schema versioning", and `detail.version` is documented only as "Currently 0 (zero) for all events"; neither is checked. If a later change depends on a field that S3 documents as introduced in a particular minor version, that version becomes the minimum, with the source cited.

**The key is used unchanged.** S3's classic event notifications URL-encode the key ("`red flower.jpg` becomes `red+flower.jpg`"). The EventBridge documentation says nothing either way, and its example key cannot show it. Registration uses `detail.object.key` exactly as delivered and never decodes it. If that assumption is wrong, objects whose keys contain spaces or reserved characters are registered as `unreadable` with reason `key_not_found`, never under a guessed decoding. Controlled repair cannot recover them, because it reads only the stored key. If the assumption proves wrong, the stored key, and so the identity, of every affected registration is wrong, and correcting them needs a separately designed procedure, a migration of those registrations or their re-registration under the correct key, which decides how old and new identities relate. That procedure is outside this specification and the implementation it describes.

**Version-specific reads.** Every read names the version id and the expected bucket owner, and none reads the latest version. Every answer must name the same version id; an answer that names another version, or none, is refused with its body closed unread, and the notification is retried, so no digest is ever computed from bytes whose version S3 did not confirm. A version missing before the handler runs is registered as `unreadable` with reason `version_not_found`, using the event's size and ETag. Access denied is a configuration fault, and throttling and server errors are transient: in each case the notification fails and is retried.

**Outcomes.**

| Situation | Outcome |
| --- | --- |
| A valid event, a readable version, a matching route and a known scope | `registered` |
| A valid event and a readable version, with no matching route or an unknown scope | `unrouted` |
| A readable version whose comparable S3 checksum disagrees with the computed one | `registered` or `unrouted`, written with the conflict recorded and the hold set |
| A valid event whose version or key cannot be found | `unreadable` |
| The same version again, agreeing with the stored facts | Duplicate recorded; nothing else changes |
| The same version again, contradicting a stored fact | Conflict recorded and hold set; acknowledged |
| The same version again, from a candidate that found a checksum mismatch, whatever the stored digest | Mismatch recorded as a conflict and hold set, with identity, discovery time and state preserved; acknowledged |
| An event for an unlisted bucket, or whose `account` is not that bucket's owner, or whose `resources` lacks the bucket | Not registered; dropped with a log entry and a metric, because it is not this deployment's evidence |
| A missing or `null` version id, an unsupported or malformed event version, or a missing bucket or key | Not registered; fails with its reason and reaches a dead-letter queue after its retries |
| Access denied, throttling, a server error or an incomplete read | Not registered; retried, then dead-lettered if it keeps failing |

**Batches from the queue.** The function receives notifications as a batch of SQS messages, each body one EventBridge event, and answers with a partial batch response, `{"batchItemFailures": [{"itemIdentifier": <messageId>}]}`, listing exactly the messages to retry; every message it does not list is deleted from the queue. Lambda reads that answer only when the event source mapping enables `ReportBatchItemFailures`. AWS documents that an exception fails the whole batch, and that the batch is also a complete failure when the answer names a message id that does not exist or names one as empty or null. So:

- **Each message is handled on its own.** Every message is registered independently, in the batch's order, and no exception raised while one is handled leaves it: an unexpected error is reported as a failure of that message, by the type of the error. What happens to one message never decides what happens to another, and a failure is listed once even if the batch carries the same message twice.
- **Acknowledged.** A message whose registration reached an outcome in the table above, `registered`, `already_registered`, `conflict_recorded` or `dropped`, is acknowledged, since a retry would not change it.
- **Retried.** A message is listed for retry, and so redelivered and finally dead-lettered, with one of these reasons: `malformed_message`, when its body is not text holding exactly one JSON object, including a body that repeats a key in any object or holds a number that is not finite, written as `NaN` or `Infinity` or overflowing as a float, such as `1e999`, anywhere in it, even in a field registration ignores, since which value is meant cannot be known; ordinary finite numbers are read as written; the event's own reason, such as `unexpected_event` or `missing_version_id`, when the event cannot identify a version; `read_denied`; `read_unavailable`; `incomplete_read`; `registry_unavailable`; `registration_missing`; or `unexpected_error`.
- **Refused whole.** An invocation that is not an SQS batch, or with a record whose `eventSource` is not `aws:sqs` or that has no message id, cannot be answered message by message, so it raises before any message is handled and the whole batch is retried. A configuration that cannot be read, a missing setting or a route configuration that does not load, fails the invocation the same way, before any request to S3 or DynamoDB, and is read again by the next one. The refusal names the setting at fault and, for the routes, the kind of problem and the file's SHA-256; it never quotes a bucket, account or other value from the configuration, and no exception that would is chained to it. SQS's approximate receive count is telemetry only: a value that is not a count of at most nine digits is left out of the log and never refuses the batch.
- **Messages not started.** Before each message the function asks how much time Lambda says is left. A message starts only while more remains than the start margin, the modeled time one notification can take before its first check of the registration margin, or without one: `HeadObject`, the `GetObject` that names a missing version, and two writes, 76 seconds with the client settings in section 9, and never less than the 60-second registration margin. The first message that does not start, and every message after it, is listed for retry without being read. A message that starts with little time left reaches the margin's check and defers its digest. Every write is conditional and tolerates its own earlier application, so a message that is retried after a lost response, or whose invocation the function's timeout ends, registers once.
- **Logging.** The function writes its own records to standard output, each one JSON object on one line, and passes none to the Lambda runtime's log handler, whose plain-text format would put the level, time and request id in front of it. Lambda sends standard output to CloudWatch as written in the default plain-text log format, and as plain text in the JSON format, so each record arrives as one JSON log event whichever format the function uses; the plain-text default is intended. Every line has `$.timestamp` (ISO-8601 UTC), `$.level` (`INFO`, or `ERROR` for a refusal), `$.request_id` when Lambda gives one, and `$.event`:
  - `registration_message`, one per message, with `$.message_id`, `$.acknowledged`, `$.outcome` and, when they apply, `$.reason`, `$.object_id`, `$.conflicts`, `$.error` (the error's type) and `$.receive_count`;
  - `registration_batch`, one per batch, with `$.records`, `$.acknowledged_records` and `$.retried_records`, which count records, so a message the batch carries twice counts twice; `$.retried_message_ids`, the distinct message ids the response names; and `$.outcomes`, the records per outcome;
  - `registration_batch_refused`, with `$.reason`, and `registration_configuration_refused`, with `$.problem`;
  - `registration_operation`, written by the repair and digest-completion functions (section 6), with `$.operation`, `$.outcome` and, when they apply, `$.object_id`, `$.operation_id`, `$.reason`, `$.conflicts` and `$.error`.

  No line carries a message body, an event field such as the bucket or key, any byte of an object, a value from the configuration, or the text of an error. Metrics come from CloudWatch metric filters defined with the infrastructure on these paths. For example, `{ ($.event = "registration_message") && ($.outcome = "dropped") }` counts dropped events, `{ $.event = "registration_configuration_refused" }` refused configurations, and `{ ($.event = "registration_operation") && ($.outcome = "failed") }` operator requests to send again. Messages to be retried are counted from the batch line: the filter `{ $.event = "registration_batch" }` with the metric value `$.retried_message_ids` adds up the distinct message ids each response names, and publishes 0 for a batch that names none. The message lines break that down by reason, with `{ ($.event = "registration_message") && ($.acknowledged IS FALSE) }` and `$.reason` as a dimension, but they count records, so a message the batch carries twice counts twice there; and CloudWatch gives a metric with dimensions no default value, so that breakdown reports nothing in a period without a match.

**Delivery is late, repeated and unordered.** Registration does not depend on order or on single delivery, because AWS documents neither at any hop:

- S3 event notifications "are designed to be delivered at least once", typically "in seconds but can sometimes take a minute or longer"; they "aren't guaranteed to arrive in the same order that the events occurred", and S3's retries can cause "duplicate S3 Event Notifications for the same object event". These statements are made for S3 event notifications in general, with EventBridge among their destinations.
- In EventBridge, "the same rule can run more than once for a single event", and delivery to a target is retried for up to 24 hours.
- SQS standard queues provide at-least-once delivery: "more than one copy of a message might be delivered", and messages can arrive out of order.
- Lambda event source mappings "process each event at least once, and duplicate processing of records can occur", and AWS recommends idempotent function code.

Identity is per version, the conditional write makes duplicates harmless, and conflict recording is idempotent. `event_time` and `sequencer` are recorded for diagnosis only: sequencers compare only between events for the same key, after left-padding the shorter with zeros. A delayed event for an older version registers that version as its own arrival; which version is current for a period is decided after registration. No delivery guarantee covers an object whose event is never sent; detecting one needs a comparison of the bucket's versions with the registry, which registration does not perform.

## 9. What Remains Unverified

Nothing in this document has been exercised on AWS. In particular:

- **Key encoding.** That `detail.object.key` in EventBridge events is the stored key, not URL-encoded. It needs a run with keys containing spaces and reserved characters. If it is wrong, the affected registrations need the separate migration or re-registration procedure described in section 8.
- **Bedrock layout.** The hour partition below the account folder comes from an AWS sample delivery, not from the documentation. Where Bedrock writes bodies larger than 100 KB is not documented.
- **CUR manifest name.** Whether the manifest is named `Manifest.json` or `{export-name}-Manifest.json` in practice.
- **CUR execution folder.** The format of the `{timestamp}` and `{execution-id}` in an execution's folder name, which the documentation does not give. Registration recognizes `YYYYMMDDTHHMMSSZ-{id}`; folders in another form would register as `unrecognized_object` until a real export shows the format.
- **Event fields.** That real events carry every field the examples show, at the event version they show.
- **Bounds.** That a 64 MiB object can be hashed well within the handler's time limit. A function timeout of 180 seconds, with the 60-second margin, is proposed for validation; neither has been measured.
- **Unnotified objects.** How often, if ever, an object arrives without an event.
- **Missing version or key.** A failed `HeadObject` carries no body, so its 404 cannot say whether the version or the key is missing. The S3 adapter then makes one `GetObject` for the same version and reads the error code from its body: `NoSuchVersion` gives `version_not_found` and `NoSuchKey` gives `key_not_found`. Which of the two S3 returns for a version id of a key that does not exist at all is not documented. This second read is kept provisionally, on three assumptions to be checked on AWS: that its 404 carries an error body naming one of the two codes; that, without `s3:ListBucket`, both reads answer 403 and the notification fails as denied rather than registering the version as missing; and that a `GetObject` that finds the version after `HeadObject` reported it missing, which the adapter treats as transient and closes unread, does not occur in practice.
- **DynamoDB conditions.** Each condition is written so that its result depends only on documented behaviour (section 6), and the requests are tested against a reference evaluator built from the documentation, not against DynamoDB.
- **Checksum reports.** That every `x-amz-checksum-*` header S3 returns other than the type, mode and algorithm carries a checksum value, that S3 never reports more than one checksum value for a version, and whether it reports a type without a value, or a value without a type, for objects written before checksum types existed. Registration treats each safely, as section 7 describes, but how often each occurs is unknown.
- **Batch handling.** That Lambda reads the partial batch response as documented once `ReportBatchItemFailures` is enabled, that each line the function writes to standard output arrives in CloudWatch as one log event that metric filters read as JSON, and how the start margin and the proposed function timeout combine in practice: a message listed because it was not started is received again, and every receipt counts toward the queue's `maxReceiveCount`, so a message repeatedly left unstarted behind slow ones could be dead-lettered without being read. How many messages a batch should carry is left to the queue's configuration.
- **Operator requests.** The repair and digest-completion functions receive their payload already decoded by the Lambda runtime, so, unlike registration reading a message body, they cannot tell whether it repeated a key or held a number that is not finite. A request should be built by a JSON encoder, not by hand. How an operator invokes them, and with which permissions and timeout, belongs to the infrastructure.
- **Client timeouts.** The S3 client's 2-second connect and 5-second read timeouts and the DynamoDB client's 2 and 4 seconds, each with two attempts, are proposals chosen so that the modeled time after the margin's last check fits within 60 seconds (section 7). None has been measured, and in particular not how often a 5-second read timeout ends a slow but healthy S3 read, or how often two attempts leave a throttled DynamoDB write to the notification's own retry.

## 10. Sources

AWS pages were retrieved on 17 December 2026. The Data Exports delivery page was read again on 18 December 2026 for what it says about execution folder names.

- **S3 and EventBridge:** [EventBridge event message structure][s3-ev-events], including both "Object Created" examples and the `event-version` rule; [Enabling EventBridge][s3-enable-eb]; [Event notifications][s3-notifications]; [Event ordering and duplicate events][s3-event-types]; [Classic event message structure][s3-content-structure], for the URL-encoded key, the version id of an unversioned bucket and sequencer comparison.
- **EventBridge, SQS and Lambda:** [EventBridge troubleshooting][eb-troubleshooting]; [SQS standard queues][sqs-standard]; [Lambda with SQS][lambda-sqs]; [partial batch responses][lambda-sqs-errors], for the response shape and when Lambda treats a batch as a complete failure; [Python logging in Lambda][lambda-python-logging], for what the runtime does with log records and standard output in each log format; [metric filter syntax][cw-filter-syntax], for JSON filter patterns; and [metric filter patterns and values][cw-metric-filters], for metric values taken from a log field, dimensions and default values; all read on 21 December 2026, except the last, read on 22 December 2026.
- **Integrity:** [S3 `Object` and its ETag][s3-object]; [Checking object integrity][s3-integrity]; [Checking object integrity for uploads][s3-integrity-upload], for full-object and composite checksums.
- **Delivery layouts:** [Bedrock model invocation logging][bedrock-logging]; [Data Exports delivery][export-delivery].
- **DynamoDB:** [`PutItem`][ddb-putitem] and [`UpdateItem`][ddb-updateitem], including `ReturnValuesOnConditionCheckFailure` and that `UpdateItem` creates a missing item; [condition functions and precedence][ddb-conditions]; [update expressions][ddb-updates]; [data types and number precision][ddb-types]; [sparse indexes][ddb-sparse]. Read again on 20 December 2026 for the adapter.
- **S3 reads:** [`HeadObject`][s3-headobject], for the generic error code of a failed `HEAD`, the expected bucket owner and checksum mode; [`GetObject`][s3-getobject]. Read on 20 December 2026.

[s3-ev-events]: https://docs.aws.amazon.com/AmazonS3/latest/userguide/ev-events.html
[s3-enable-eb]: https://docs.aws.amazon.com/AmazonS3/latest/userguide/enable-event-notifications-eventbridge.html
[s3-notifications]: https://docs.aws.amazon.com/AmazonS3/latest/userguide/EventNotifications.html
[s3-event-types]: https://docs.aws.amazon.com/AmazonS3/latest/userguide/notification-how-to-event-types-and-destinations.html
[s3-content-structure]: https://docs.aws.amazon.com/AmazonS3/latest/userguide/notification-content-structure.html
[eb-troubleshooting]: https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-troubleshooting.html
[sqs-standard]: https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/standard-queues.html
[lambda-sqs]: https://docs.aws.amazon.com/lambda/latest/dg/with-sqs.html
[lambda-sqs-errors]: https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-errorhandling.html
[lambda-python-logging]: https://docs.aws.amazon.com/lambda/latest/dg/python-logging.html
[cw-filter-syntax]: https://docs.aws.amazon.com/AmazonCloudWatch/latest/logs/FilterAndPatternSyntax.html
[cw-metric-filters]: https://docs.aws.amazon.com/AmazonCloudWatch/latest/logs/FilterAndPatternSyntaxForMetricFilters.html
[s3-object]: https://docs.aws.amazon.com/AmazonS3/latest/API/API_Object.html
[s3-integrity]: https://docs.aws.amazon.com/AmazonS3/latest/userguide/checking-object-integrity.html
[s3-integrity-upload]: https://docs.aws.amazon.com/AmazonS3/latest/userguide/checking-object-integrity-upload.html
[bedrock-logging]: https://docs.aws.amazon.com/bedrock/latest/userguide/model-invocation-logging.html
[export-delivery]: https://docs.aws.amazon.com/cur/latest/userguide/dataexports-export-delivery.html
[ddb-putitem]: https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_PutItem.html
[ddb-sparse]: https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/bp-indexes-general-sparse-indexes.html
[ddb-updateitem]: https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_UpdateItem.html
[ddb-conditions]: https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Expressions.OperatorsAndFunctions.html
[ddb-updates]: https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Expressions.UpdateExpressions.html
[ddb-types]: https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/HowItWorks.NamingRulesDataTypes.html
[s3-headobject]: https://docs.aws.amazon.com/AmazonS3/latest/API/API_HeadObject.html
[s3-getobject]: https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html
