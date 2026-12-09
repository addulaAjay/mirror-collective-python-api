# Reflection Room V1.1: chat capture pipeline (B4)

Handoff V1.1 §2 (stages 1–2), §4 and §13–§14. A saved, user-written chat turn
becomes pattern observations without slowing the chat reply.

```
POST /api/mirrorgpt/chat
  └─ saves the user turn + reply (messages table)
  └─ CaptureEnqueuer.enqueue_chat_turn   (best-effort, ≤1.5 s, never raises)
        └─ SQS  <service>-pattern-capture-<stage>       ids only, no text
              └─ patternCapture Lambda (batch 5, max 2 concurrent)
                    └─ CaptureProcessor
                          ├─ re-read the saved turn (ownership checked)
                          ├─ PatternExtractor (gpt-4o-mini, B3)
                          └─ PatternObservationRepo.save_source_result
              └─ after 3 failed receives → <service>-pattern-capture-dlq-<stage>
                    └─ alarm  …-pattern-capture-dlq  → OpsAlertTopic
```

The snapshot is still built on read from the stored observations
(`PatternSnapshotService`), so B4's acceptance is "a stored observation,
visible in `GET /echo/snapshot` on the next read". Persisting, publishing
atomically and invalidating snapshots on store/delete (§4, §13) is B6. See
"B6 dependencies" below.

## What gets captured

- Only `role == "user"` turns of a conversation the sender owns.
- Not attachment (photo) turns: their stored text includes a model-written
  image description, which is not the user's own words.
- The queue message carries `user_id`, `conversation_id`, `source_id`
  (message id), `source_version`, `message_ts` and `enqueued_at`. The consumer
  re-reads the text, so chat text never sits in SQS, the DLQ or a redrive.
- Context: up to 6 earlier turns are shown to the extractor for meaning only;
  only the new turn can produce evidence (B3).

## Idempotency and deletion

| Case | Behaviour |
| --- | --- |
| Same message delivered twice | Second delivery finds the accepted source marker and stops (`replayed`); no model call, no new rows |
| Extraction error | Error marker stored (never a zero observation), record retried by SQS, DLQ after 3; the app's Retry can also re-enqueue it (see "Analysis status and Retry") |
| Capture switch unreadable (SSM error) | Record not acknowledged: retryable error, SQS redelivers; DLQ if the outage outlasts the retries |
| Message gone, or conversation not owned by the user | Evidence for that source removed, tombstone written (`deleted`) |
| Result arrives after the source was deleted | Tombstone blocks it (repo, B2) |
| Deletion lands while a result is being written | Deleters write the tombstone / `~erased` marker first, then delete rows; the writer re-checks after its puts and rolls its rows back. Either way no observation survives (reads are strongly consistent) |
| Account deleted (`DELETE /api/auth/account`) | The `~erased` marker is written on the request path, so later results are ignored and the Reflection Room routes refuse the account; the account-erasure job then removes every row of every Reflection Room table ([ACCOUNT_ERASURE.md](ACCOUNT_ERASURE.md)) |
| Conversation deleted (`ConversationService.delete_conversation`) | Evidence for each user turn removed + tombstoned |
| Edited message | **Chat has no message edit today.** The pipeline is ready: an edit path must bump the stored message's `version` and enqueue the new `source_version`; older events are then skipped and the repo supersedes older versions |
| Single-message delete | **Not available today.** A future route should call `erase_conversation_evidence(user_id, [message])` |

There is no conversation-delete HTTP route today either; the service method is
covered so a future route gets erasure for free. Erasure never fails the
user-facing deletion; a conversation-scope failure is logged at ERROR as
`pattern evidence erasure failed: user_id=…` for out-of-band cleanup.

## Turning it on

Capture shipped **off** on every stage. Current setting (owner decision
2026-12-08): `production-v2` = `all`, `staging` = `off`. The switch is the SSM parameter
`/mirror-collective/<stage>/reflection-room/capture-mode`, not a Lambda
environment variable (the environment is at its 4 KB limit). Values:

- `off` — nothing is enqueued (default; also any unrecognised value or a
  missing parameter)
- `testers` — only users who can see Reflection Room (`core/feature_flags.py`)
- `all` — every saved user chat turn

If the parameter cannot be read (SSM error or a read slower than 1 s), the
mode is `unknown`, cached for 30 s (a readable value is cached for 5 min):

- the API **skips the enqueue** for that turn; chat never fails or waits on it;
- the consumer **does not acknowledge** the record as skipped: it raises a
  retryable error, SQS redelivers it after the visibility timeout, and a
  record whose retries outlast the outage reaches the alarmed DLQ (redrive it
  once SSM is healthy). Look for `pattern capture mode unreadable` in either
  log group.

### The durable kill switch is `serverless.yml`

The parameter is a CloudFormation resource (`PatternCaptureModeParameter`).
A manual `aws ssm put-parameter` is **not durable**: CloudFormation does not
watch the live value, and the next deploy that changes the template value
rewrites it. So:

1. **Durable off (the real kill switch):** set
   `custom.patternCapture.mode.<stage>: 'off'` in `serverless.yml` and deploy.
   Quote the value: bare `off` is a YAML boolean.
2. **Immediate off while that deploy is on its way (optional):**

   ```bash
   aws ssm put-parameter --overwrite --type String \
     --name /mirror-collective/production-v2/reflection-room/capture-mode --value off
   ```

   Treat this as temporary until step 1 is merged and deployed; never leave a
   manual value that differs from `serverless.yml`.

Running API and consumer containers pick up a change within 5 minutes
(cache TTL). The consumer checks the same switch (and the tester list) before
every record, so `off` also stops the backlog already in the queue and any
DLQ redrive: those records are acknowledged as `skipped` with no model call
and are not processed later (their pending markers are cleared, so the app
does not show "analysis failed" for them). To drop the backlog immediately
instead of waiting for the cache, also run
`aws sqs purge-queue --queue-url <pattern-capture queue URL>`.

Normal change (tracked in git) is the same as step 1: edit
`custom.patternCapture.mode` for the stage, e.g. `production-v2: 'testers'`,
and deploy.

Recommended rollout: `testers` first, confirm in the `patternCapture` logs
(`pattern capture processed: … status=stored`) and in the observations table,
then `all`.

## Operations

- **DLQ alarm fired**: read the `patternCapture` log group (look for
  `pattern extraction failed` and the OpenAI failure alarm first). After the
  cause is fixed, redrive:
  ```bash
  aws sqs start-message-move-task \
    --source-arn <pattern-capture-dlq ARN> \
    --destination-arn <pattern-capture queue ARN>
  ```
  Redriving is safe: processing is idempotent and deleted sources stay deleted.
  Malformed (poison) bodies are acknowledged and logged at ERROR as
  `pattern capture poison message dropped …` rather than retried, so DLQ
  entries are real processing failures.
- **Backlog alarm** (oldest message > 15 min): the consumer is failing or
  throttled; check its errors and the `maximumConcurrency` setting.
- Logs carry ids, versions, counts and reason codes only, never chat text.
- Enqueue latency (added to the chat reply) is in the API log line
  `pattern capture enqueued: … elapsed_ms=N`; watch it after turning on
  `testers`.
- Account deletion writes the `~erased` marker inline and queues the bulk
  delete on the account-erasure queue; see [ACCOUNT_ERASURE.md](ACCOUNT_ERASURE.md).

## Analysis status and Retry (§7, §14)

`GET /echo/snapshot` reports `analysis_status` for the user's **newest**
source (by when it was said):

| Newest source marker | `analysis_status` |
| --- | --- |
| none, or `complete` | `complete` |
| `pending` (written by the enqueue, before the SQS send) | `pending` |
| `pending` for longer than `analysis_pending_timeout_minutes` (60) | `error` |
| `error` (extraction failed; SQS is also retrying it) | `error` |

- The enqueue writes the `pending` marker **before** sending, conditionally
  (never over an existing marker), so a fast consumer's result is never
  overwritten. A failed marker write does not stop the send.
- The consumer replaces it with `complete` / `error` (keeping
  `conversation_id`, `message_ts` and `retry_count`), or removes it when it
  deliberately does not process the turn (capture off for the user, not a
  user turn, account erased), so those never time out into `error`.
- The timeout (`src/app/data/patterns/scoring.rr-1.1.yaml`, 60 min) must
  outlast every delivery SQS may still make of the original record:
  `VisibilityTimeout` x `maxReceiveCount` (720 s x 3 = 36 min) plus the
  queue delay before the first receive (backlog alarm at 15 min). A shorter
  timeout lets Retry re-enqueue a record SQS still holds, so the extraction
  runs twice. `tests/test_pattern_capture_infra.py` reads both
  `serverless.yml` and the YAML and fails if this stops holding; change them
  together.
- **Retry** is the app re-reading `GET /echo/snapshot` (no new endpoint, no
  app change). When the read is `error`, `capture/recovery.py` re-enqueues
  that newest source and the response says `pending`, which the app polls.
  Guards: capture must be on for the user (an `unknown` switch never
  retries); one retry per user per `analysis_retry_min_interval_seconds` (60,
  a `~requeue` row claimed with a conditional write); at most
  `analysis_retry_max_per_source` (3) retries per source, each one model
  call; the marker flip is conditional so concurrent reads enqueue once; a
  failed send restores `error`. It never fails or stalls the read (1.5 s
  budget, errors logged as `pattern analysis retry failed`).
- **Recovery triggers on GET, not on a button.** Any `GET /echo/snapshot`
  that sees `error` runs it: the app's Retry, its pending poll, or simply
  opening the Reflection Room. The guards above are what bound it, not the
  UI. Telemetry (log line -> CloudWatch metric in `MirrorCollective`):
  `analysis_retry_enqueued` -> `PatternAnalysisRetryEnqueued` (one per
  re-enqueue) and `analysis_retry_exhausted` -> `PatternAnalysisRetryExhausted`
  (each read that finds the newest source already at the retry cap; such a
  source stays `error`). Both lines carry the source id only.
- `analysis_status` is a per-read overlay: it never changes `snapshot_id`.

## B6 dependencies (not done in B4)

- **Publish / invalidate.** Atomic snapshot publish (B6). Conversation
  deletion invalidates the published `current` pointer through
  `PatternSnapshotRepo.invalidate` (see `erasure.py`); account deletion
  removes the snapshot rows outright (`ACCOUNT_ERASURE.md`). Either way
  pointer-only readers such as the chat preflight stop seeing deleted
  patterns at once; the next `GET /echo/snapshot` republishes.

## Cost and load

One gpt-4o-mini call per captured user turn (≤900 output tokens, 2 attempts
max). Consumer concurrency is capped at 2 Lambdas × 5 records.

## Code

- `src/app/services/patterns/capture/` — `message.py`, `mode.py`,
  `enqueue.py`, `source_reader.py`, `processor.py`, `erasure.py`
- `src/app/jobs/pattern_capture_job.py` — SQS handler (partial batch failures)
- `serverless.yml` — `patternCapture` function, `PatternCaptureQueue`,
  `PatternCaptureDLQ`, `PatternCaptureModeParameter`, two alarms, IAM,
  `custom.patternCapture`
- Tests: `tests/test_pattern_capture_*.py`, `tests/test_mirrorgpt_chat_capture.py`
