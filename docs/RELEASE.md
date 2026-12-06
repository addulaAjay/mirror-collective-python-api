# Release & Environments

Two isolated AWS environments, one Serverless service (`mirror-collective-python-api`).

| Env | Serverless stage | Deploy trigger | Cognito pool | API URL |
|-----|------------------|----------------|--------------|---------|
| **staging** | `staging` | push to `main` (runs alongside prod for now) | staging pool (`STAGING_COGNITO_*`) | `<staging-id>.execute-api.us-east-1.amazonaws.com` |
| **production** | `production-v2` | push to `main`, after approval on the `production` GitHub Environment | prod pool (`PROD_COGNITO_*`) | `https://ct3onxgeol.execute-api.us-east-1.amazonaws.com` |

Everything except Cognito/SES is created per-stage by CloudFormation (tables, buckets, IAM roles are suffixed with the stage name), so the two environments share **no** DynamoDB tables, S3 buckets, or SNS platform apps. Cognito user pools are external and separate per env.

---

## Day-to-day release flow

```
feature branch ──PR──► main ──(CI: test, build once)──┬──► deploy STAGING   (automatic)
                                                     └──► deploy PRODUCTION (waits for approval
                                                                             in the Actions UI)
```

`develop` is retired: it let staging drift 92 commits behind `main`.

**Transitional (2026-12-06):** staging and production deploy in parallel.
The staging stack is being recreated (see `TESTFLIGHT_ENVIRONMENT_PLAN.md` in the
workspace). Once it is green, production will also require a successful staging
deploy (`needs: [build, deploy-staging]`).

**Approval gate:** add yourself as a required reviewer under
Settings → Environments → `production`. Until a reviewer is set, prod deploys
run unattended as before.

### Rollback

Revert the offending commit on `main` and push (redeploys the previous code), or
`git revert <sha>`. There is no automatic rollback; forward-fix via `main`.

---

## One-time setup (AWS + GitHub console — required before the first staging deploy)

These cannot be done from the repo; do them once.

### 1. Create the staging Cognito user pool
Run the helper (creates the pool + app client with the exact settings the API
needs, and offers to push the three secrets via `gh`):
```bash
./scripts/create_staging_cognito.sh
```
Before running, diff against prod so anything custom (Lambda triggers, MFA,
password policy, SES email config) is matched — the script header shows the
`describe-user-pool` commands. It captures:
- User Pool ID → `STAGING_COGNITO_USER_POOL_ID`
- App Client ID → `STAGING_COGNITO_CLIENT_ID`
- App Client secret → `STAGING_COGNITO_CLIENT_SECRET`

### 2. Create staging SNS/APNs platform apps (push)
```bash
# --stage staging maps to APNs SANDBOX (matches Debug/dev builds).
python scripts/setup_apns_platform_app.py --stage staging --p8 ./AuthKey_XXXXXXXXXX.p8
```
This writes the SSM params (`/mirror-collective/staging/sns/ios-app-arn`, …) the
deploy reads.

### 3. Add GitHub repo secrets (`STAGING_*`)
Settings → Secrets and variables → Actions. The deploy-staging job reads:
`STAGING_COGNITO_USER_POOL_ID`, `STAGING_COGNITO_CLIENT_ID`,
`STAGING_COGNITO_CLIENT_SECRET`, `STAGING_OPENAI_API_KEY`,
`STAGING_SES_SENDER_EMAIL`, `STAGING_SNS_TOPIC_ARN`, `STAGING_APP_URL`,
`STAGING_SHARE_TOKEN_SECRET`, `STAGING_SHARE_BASE_URL`,
`STAGING_APPLE_APP_STORE_KEY_ID`, `STAGING_APPLE_APP_STORE_ISSUER_ID`,
`STAGING_APPLE_APP_STORE_PRIVATE_KEY`, `STAGING_APPLE_APP_STORE_APP_APPLE_ID`.
(OpenAI / Apple keys may reuse the prod values; `SHARE_TOKEN_SECRET` must be a
new random secret; `SHARE_BASE_URL`/`APP_URL` point at the staging API URL.)

### 4. First staging deploy
Either push to `develop`, or run locally once to bootstrap the stack:
```bash
export STAGE=staging COGNITO_USER_POOL_ID=... COGNITO_CLIENT_ID=... ...
serverless deploy --stage staging --verbose
aws s3 sync emails/email-assets s3://mirror-collective-email-assets-staging/ \
  --cache-control "public, max-age=31536000"
```
Note the printed API Gateway URL — that is the staging base URL.

---

## App wiring

- **Production**: no change — the app hardcodes the prod URL as `PROD_HOST` and
  release/TestFlight builds always use it.
- **Staging**: dev builds point at staging via an env override:
  ```bash
  MIRROR_API_BASE_URL=https://<staging-id>.execute-api.us-east-1.amazonaws.com
  ```
  (see `src/constants/config/config.ts` — `HOST_OVERRIDE`). Release builds ignore
  this override, so a staging URL can never ship to the App Store.

---

## Smoke test (run on staging after each deploy)

1. Sign up → receive verification email → verify → log in.
2. MirrorGPT: send a message, get a reply.
3. Echo Vault: upload an echo (image/audio) → confirm it lands in the
   `-staging` bucket/table.
4. IAP (sandbox): start trial / purchase → verify activation.
5. Delete account → confirm you can no longer log in.
6. Confirm all writes landed in `*-staging` tables and **nothing** touched prod.
