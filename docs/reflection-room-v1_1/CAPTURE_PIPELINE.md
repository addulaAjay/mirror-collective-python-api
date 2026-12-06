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
| Extraction error | Error marker stored (never a zero observation), record retried by SQS, DLQ after 3 |
| Message gone, or conversation not owned by the user | Evidence for that source removed, tombstone written (`deleted`) |
| Result arrives after the source was deleted | Tombstone blocks it (repo, B2) |
| Deletion lands while a result is being written | Deleters write the tombstone / `~erased` marker first, then delete rows; the writer re-checks after its puts and rolls its rows back. Either way no observation survives (reads are strongly consistent) |
| Account deleted (`DELETE /api/auth/account`) | `erase_user` removes every row and writes an `~erased` marker; later results are ignored |
| Conversation deleted (`ConversationService.delete_conversation`) | Evidence for each user turn removed + tombstoned |
| Edited message | **Chat has no message edit today.** The pipeline is ready: an edit path must bump the stored message's `version` and enqueue the new `source_version`; older events are then skipped and the repo supersedes older versions |
| Single-message delete | **Not available today.** A future route should call `erase_conversation_evidence(user_id, [message])` |

There is no conversation-delete HTTP route today either; the service method is
covered so a future route gets erasure for free. Erasure never fails the
user-facing deletion; a failure is logged at ERROR as
`pattern evidence erasure failed: user_id=…` for out-of-band cleanup.

## Turning it on

Capture ships **off** on every stage. The switch is the SSM parameter
`/mirror-collective/<stage>/reflection-room/capture-mode`, not a Lambda
environment variable (the environment is at its 4 KB limit). Values:

- `off` — nothing is enqueued (default; also used for any unreadable value)
- `testers` — only users who can see Reflection Room (`core/feature_flags.py`)
- `all` — every saved user chat turn

Normal change (tracked in git): edit `custom.patternCapture.mode` in
`serverless.yml` for the stage, e.g. `production-v2: 'testers'`, and deploy.
Quote the value: bare `off` is a YAML boolean.

Emergency kill switch (no deploy):

```bash
aws ssm put-parameter --overwrite --type String \
  --name /mirror-collective/production-v2/reflection-room/capture-mode --value off
```

Running API and consumer containers pick up a change within 5 minutes
(cache TTL). The consumer checks the same switch (and the tester list) before
every record, so `off` also stops the backlog already in the queue and any
DLQ redrive: those records are acknowledged as `skipped` with no model call
and are not processed later. To drop the backlog immediately instead of
waiting for the cache, also run
`aws sqs purge-queue --queue-url <pattern-capture queue URL>`.

**Template drift.** CloudFormation only writes the parameter when the
template value changes. After an emergency `off`, a later deploy with an
unchanged template keeps the live `off`; but the next deploy that changes the
stage value overwrites whatever is live. So the follow-up PR to an emergency
`off` must set `custom.patternCapture.mode.<stage>: 'off'` in `serverless.yml`,
so the template and the live value agree.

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
- Account deletion erases pattern rows inline, marker first, then deletes in
  batches of 25. If the request is cut short, the marker already blocks late
  results; finish the rows out of band (`pattern evidence erasure failed`).

## B6 dependencies (not done in B4)

- **Pending / error visibility (§7, §14).** B4 writes `error` source markers
  but nothing reads them yet, and a queued turn has no record until it is
  processed. B6 should derive `analysis_status` from the user's latest
  captured message timestamp vs. the latest source marker (`pending` if no
  marker yet, `error` if the latest marker is `error`), never a calm
  `complete`.
- **Recovering error sources.** Today only a DLQ redrive re-runs a failed
  extraction. B6 should decide between re-enqueueing `error` sources when the
  user's next turn is captured, or a re-extract endpoint the app's Retry can
  call (PLAN.md open item "analysis_error recovery").
- **Publish / invalidate.** Atomic snapshot publish and invalidation on
  observation store or delete (§4, §13).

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
