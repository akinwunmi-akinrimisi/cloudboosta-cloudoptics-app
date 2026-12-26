# ADR-037: Daily anchors of the audit chains' heads in S3 with Object Lock

**Status:** Proposed 26 Dec 2026. Built and off: the job runs once `CLOUDOPTICS_AUDIT_ANCHOR_BUCKET` is set on the worker (owner actions below).

## Context

The audit log is append-only and hash-chained per workspace, plus one platform chain: `row_hash = sha256(prev_hash || canonical_json(row))` (`audit/log.py`; docs/09 §1.5, docs/11b). The hash has no key, on purpose: anyone holding an export can re-verify it without a secret.

Each chain's head is recorded daily outside the database, where no database role can change it. docs/11b and docs/10 (T12) describe "a daily verification job" and a "monthly export to write-once storage". The chain is also verified when an admin opens the audit log (`audit/routes.py`) and in the restore test (RB-11).

## Decision

### 1. A daily job records every chain's head outside the database

`audit:audit.anchor` (`audit/jobs.py`, daily at 03:17 UTC, queue `connections`) runs `audit/anchor.py`:

1. Reads the newest anchor from S3 (ListObjectsV2 on the prefix `audit-anchors/`, then GetObject). The job names each anchor `audit-anchors/YYYY-MM-DDTHHMMSSZ.json`, the UTC time it was written (`audit-anchors/2027-01-04T031700Z.json`). The newest anchor is the one with the latest time in that exact format that is not later than the run. Any other object under the prefix (another name, a folder, a time after the run) is left out and logged at ERROR, once per run: `audit anchor ignored <n> objects under audit-anchors/ that are not anchors: <keys>`.
2. Lists the chains: the platform chain, every workspace with audit rows (`audit_chain_tenants()`, migration 0091, in the scheduler's scope) and every chain the newest anchor names.
3. Checks each chain in one read-only REPEATABLE READ transaction: a workspace's in its own scope, the platform's in the staff console's scope (`app.support_console`, the only scope that shows platform rows; the transaction cannot write). The chain must verify (`verify_chain`), and if the newest anchor names it, its row with the anchored id must still be there with the anchored `row_hash`. The same snapshot gives the chain's head.
4. Writes a new anchor: `{"format": 1, "writtenAt": ..., "chains": {"<workspace id>" or "platform": {"lastId": ..., "rowHash": "<hex>"}}}`, with `ChecksumAlgorithm=SHA256` (S3 requires `Content-MD5` or `x-amz-sdk-checksum-algorithm` on uploads to an Object Lock bucket).

S3 is read before and written after the database work, never while a connection is held (ADR-029 §8). The S3 client is the broker's (`connectors/aws.py`, `broker_client`), in `CLOUDOPTICS_AUDIT_ANCHOR_REGION` (default `eu-west-2`). An S3 or credentials error fails the run and is logged at ERROR with its type, and for an S3 error its code and operation, never its message: `audit anchor not written: ClientError AccessDenied on PutObject`, `audit anchor not written: EndpointConnectionError`.

### 2. Verification fails on any mismatch with the newest anchor

A chain that does not verify, or whose anchored row is changed or gone, is logged at ERROR:

- `audit chain <chain> does not match: it does not verify`
- `audit chain <chain> does not match: the row with id <id> of anchor <key> is changed or gone`

The new anchor then keeps that chain's anchored head, not the database's, so the check fails again every day until someone has looked. A newest anchor that cannot be read is logged at ERROR (`audit anchor not written: <key> ...`) and nothing is written. Rows appended after an anchor match: the anchored row is still there, and the chain verifies through it.

**Accepting a changed chain** (after an investigation, for example a restore to a point before the newest anchor) is a deliberate act by someone with write access to the bucket:

1. Copy the newest anchor and replace that chain's entry with its current head (`SELECT id, encode(row_hash, 'hex') FROM audit_log WHERE tenant_id = '<id>' ORDER BY id DESC LIMIT 1`, or `tenant_id IS NULL` for the platform).
2. Upload it under a key in the job's exact format, `audit-anchors/YYYY-MM-DDTHHMMSSZ.json`, with the current UTC time: later than the newest anchor and not later than the next run (for example `audit-anchors/2027-01-05T101500Z.json`). Any other name is ignored and logged. Upload it with a checksum (`aws s3api put-object ... --checksum-algorithm SHA256`), as Object Lock requires.

The anchors before it stay in the bucket.

### 3. The bucket: Object Lock in compliance mode

"In compliance mode, a protected object version can't be overwritten or deleted by any user, including the root user in your AWS account. When an object is locked in compliance mode, its retention mode can't be changed, and its retention period can't be shortened" (S3 user guide, Object Lock). A bucket's default retention applies to "every object version placed in the bucket". The bucket has a default retention in compliance mode, so every anchor gets it on upload; the job sends no retention of its own.

### 4. Off until the bucket exists

Without `CLOUDOPTICS_AUDIT_ANCHOR_BUCKET` the job logs `audit anchor off: CLOUDOPTICS_AUDIT_ANCHOR_BUCKET is not set` and does nothing else. The setting is read by the worker only.

### 5. Migration 0091

`audit_chain_tenants()` returns the distinct `tenant_id` of the workspace rows and nothing else, and only in a transaction marked with the scheduler's scope (`app_scheduler()`, migration 0003; the job sets it with `scheduler_scope`); in any other transaction it returns no rows. SECURITY DEFINER with a fixed `search_path`, owned by the table owner (as `audit_platform_head()`, 0037); EXECUTE is revoked from PUBLIC and granted to the app role only. FORCE row-level security binds the owner too (`doadmin` on staging is not a superuser), so `audit_chains_owner` lets the owner, and the function running as it, read every row; the owner can already disable RLS on its own table, so this adds no power. The app role still reads one workspace's rows at a time.

## Owner actions

1. Create the bucket in the broker's AWS account, Region `eu-west-2` (or set `CLOUDOPTICS_AUDIT_ANCHOR_REGION`): Object Lock enabled at creation (it turns versioning on, and neither can be turned off later), Block Public Access on, default retention **compliance mode, 3 years** (docs/09: the audit log is archived for 3 years). Compliance retention cannot be shortened, even by the root user.
2. Allow the broker principal (the IAM user or the Roles Anywhere role the worker uses) on that bucket only:
   - `s3:ListBucket` on `arn:aws:s3:::<bucket>` with the condition `StringLike` `s3:prefix` `audit-anchors/*`;
   - `s3:GetObject` and `s3:PutObject` on `arn:aws:s3:::<bucket>/audit-anchors/*`.
   No delete, retention or bucket-configuration permission is needed.
3. Set `CLOUDOPTICS_AUDIT_ANCHOR_BUCKET` (and the Region if not `eu-west-2`) on the worker, through the provisioning script that owns the app spec.
4. Alert on the worker's log lines that start `audit chain `, `audit anchor not written` and `audit anchor ignored`. App Platform's alerts are metric-only, so this needs log forwarding to a destination with log alert rules (ADR-009); until then, read them with `doctl apps logs`.

## Consequences

- Until the bucket exists the job only logs that it is off.
- The chain is tamper-evident up to the newest anchor: rewriting a row at or before an anchored row changes that row's hash, and the next run reports it. Rows written since the last anchor (at most a day) are covered by the next one.
- Every anchor stays in the bucket for its retention, so an investigation reads the whole history; only the broker principal may write to it (owner actions). The broker credentials and the database owner's are separate secrets.
- Each run reads every chain in full. At the pilot's size that is seconds; the job's deadline is the default 15 minutes, and a chain that grows past that needs checking from the newest anchor onwards instead.
- The monthly export to write-once storage (docs/11b) is still to be built; the anchors make an export checkable against a head recorded the same day.

## Alternatives considered

- **A keyed chain (HMAC).** Anyone re-verifying an export would need the key. Rejected: the unkeyed chain plus an outside anchor gives the same assurance without a secret to share.
- **Anchors in the database.** Rejected: the anchors must live outside the database that holds the chain.
- **Governance mode.** Users granted a special permission can delete an object or shorten its retention; in compliance mode no one can, the root user included.

## Sources (read 26 Dec 2026)

- Amazon S3 user guide, Locking objects with Object Lock (compliance and governance modes, default retention, versioning): https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-lock.html ; Object Lock considerations ("The `Content-MD5` or `x-amz-sdk-checksum-algorithm` header is required for any request to upload an object with a retention period configured using Object Lock"; "After you enable Object Lock on a bucket, you can't disable Object Lock or suspend versioning for that bucket"): https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-lock-managing.html
- Amazon S3 API Reference, ListObjectsV2, GetObject, PutObject (`ChecksumAlgorithm`): https://docs.aws.amazon.com/AmazonS3/latest/API/API_ListObjectsV2.html , https://docs.aws.amazon.com/AmazonS3/latest/API/API_PutObject.html
- PostgreSQL 16, Transaction Isolation (REPEATABLE READ sees one snapshot): https://www.postgresql.org/docs/16/transaction-iso.html ; CREATE FUNCTION (SECURITY DEFINER, "Writing SECURITY DEFINER Functions Safely"): https://www.postgresql.org/docs/16/sql-createfunction.html ; Row Security Policies (FORCE binds the table owner): https://www.postgresql.org/docs/16/ddl-rowsecurity.html
- Procrastinate, periodic tasks: https://procrastinate.readthedocs.io/en/stable/howto/advanced/cron.html
