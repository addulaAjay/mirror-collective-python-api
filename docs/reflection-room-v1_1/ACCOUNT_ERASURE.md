# Account erasure: Reflection Room data (handoff §14)

When a user deletes their account (`DELETE /api/auth/account`), every
Reflection Room record they own is removed. Code:
`src/app/services/account_erasure.py`, `src/app/jobs/account_erasure_job.py`,
`src/app/api/erasure_gate.py`.

## What is erased

| Table (`custom.names`) | Repo method |
|---|---|
| `DYNAMODB_PATTERN_OBSERVATIONS_TABLE` (observations, source markers, tombstones) | `PatternObservationRepo.erase_user` (keeps the `~erased` marker) |
| `DYNAMODB_PATTERN_SNAPSHOTS_TABLE` (published `current` pointer + `snap#` history) | `PatternSnapshotRepo.delete_for_user` |
| `DYNAMODB_PRACTICE_RECORDS_TABLE` (rr-1.1 recommendations, completions) | `PracticeRecordRepo.delete_for_user` |
| `DYNAMODB_PRACTICE_COMPLETIONS_TABLE` (V1 completions) | `PracticeCompletionRepo.delete_for_user` |
| `DYNAMODB_USER_PERSONALIZATION_TABLE` (flags, Private Mode, practice history) | `UserPersonalizationRepo.delete_for_user` |
| `DYNAMODB_ECHO_LOOP_STATE_TABLE` (legacy V1 loop state) | `EchoLoopStateRepo.delete_for_user` |
| `DYNAMODB_REFLECTION_SESSIONS_TABLE` (quiz motif sessions, via the `user_id-created_at-index` GSI) | `ReflectionSessionRepo.delete_for_user` |

Each `delete_for_user` pages through a query (strongly consistent on the
base table; the sessions GSI cannot be) and deletes with `batch_writer`.
All are idempotent.

Not covered here (not Reflection Room): MirrorGPT tables such as pattern
loops, mirror moments, life anchors, conversations and messages.

## Flow

1. **Request path** (fast, bounded): BEFORE the Cognito user and the
   profile are deleted, the controller calls
   `AccountErasureRequester.request(user_id)`. Requested afterwards, a Lambda
   that died between the Cognito delete and the request left no marker and
   no job, and the client's retry failed on the missing Cognito user. Now a
   retry requests the erasure again (idempotent). A Cognito
   `UserNotFoundException` for the profile's email is double-checked by `sub`
   (`ListUsers`, exact match): a login found that way is deleted; only if
   none exists is it "already deleted". A failed lookup fails the request, so
   a live login is never reported deleted. Trade-off: if Cognito then
   fails for another reason, the account survives with its Reflection Room
   data erased and gated (401); the user's retry of the deletion finishes it.
   The request:
   - writes the `~erased` marker in the observations table. From then on
     every Reflection Room router refuses the account with 401
     (`reject_erased_account`) and no queued capture result can write.
     Access tokens are checked locally and stay valid up to an hour after
     deletion, so this gate is what makes the data unreadable at once;
   - sends `{"type": "account_erasure", "user_id", "requested_at"}` to the
     account-erasure queue. If the send fails it runs the erasure inline
     (12 s budget). It never fails the account deletion.
2. **Job** (`accountErasure` Lambda, batch size 1): runs every step even if
   one fails, then reports the record as failed so SQS retries it. The
   queue's `DelaySeconds: 60` lets any request that passed the gate before
   the marker finish first (API timeout 30 s), so it cannot write a row back
   after the job deleted it.
3. After 5 failed attempts the message moves to the DLQ (14 days).

## Alarms

- `…-account-erasure-failures`: any `reflection room erasure failed` log
  line, from the API (marker write failed; queue and inline both failed)
  or from the job (a failed attempt, which SQS retries). The line carries
  the user id and the failing step or stage.
- `…-account-erasure-dlq`: a job exhausted its retries.

## Runbook

- **Job failing**: check the `accountErasure` logs for `step=` and
  `error_type=`. Fix the cause; the job retries by itself until it reaches
  the DLQ. Then redrive the DLQ to the queue (SQS console, "Start DLQ
  redrive"). Re-running is safe.
- **Request path failed** (`stage=inline`): the account has no job queued.
  Send one by hand (body as above, the user id from the log line) to
  `mirror-collective-python-api-account-erasure-<stage>`.
- **`stage=mark` only**: the job still ran (it writes the marker again
  first); until then the account's data stayed readable with a live token.
  No action unless the job also failed.
- **Accounts deleted before the cascade was deployed** (or whose erasure
  was lost): `scripts/find_unerased_rr_accounts.py` lists owner ids in the
  7 tables whose Cognito user no longer exists, with counts per table. It is
  read-only by default; review its `--output` file, then re-run with
  `--ids-file <file> --execute --confirm <stage>` to send erasure jobs to the
  queue above (it never deletes itself, re-checks each id on a fresh scan,
  and refuses an empty pool or more than `--max-orphan-ratio` orphaned
  owners, which would mean the wrong `--user-pool-id`). Operator only.
- **Half-deleted account** (data gated, login alive): the deletion wrote the
  `~erased` marker and then the Cognito delete failed, and the user did not
  retry. They can still sign in, but every Reflection Room call returns 401.
  The finder lists these on every run as "marked erased but login still
  live" and never enqueues them. Confirm with the user, then find the login
  by sub (its username may not be the email):
  `aws cognito-idp list-users --user-pool-id <pool> --filter 'sub = "<id>"'`,
  delete it (`aws cognito-idp admin-delete-user --username <username>`) and
  the profile row. The marker only proves the erasure was queued, not that
  it finished: re-run the finder afterwards, and any rows left behind show
  up as orphans to enqueue.
