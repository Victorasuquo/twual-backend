# Deploying Twual to AWS

The frontend stays on Vercel. The backend runs on AWS from **one Docker image** with four roles,
picked by the container command (`scripts/entrypoint.sh`):

| Role | What it runs | How many |
|---|---|---|
| `api` | uvicorn (FastAPI), behind an Application Load Balancer | 2+ tasks, autoscale on CPU |
| `worker` | Celery worker: emails, reminders, ingestion, expiry | 1+ tasks |
| `beat` | Celery beat scheduler (crontab, Africa/Lagos) | **exactly 1** task |
| `migrate` | `alembic upgrade head` | one-off task per release, before the api rolls |

Managed services outside AWS: Supabase (Postgres), MongoDB Atlas, Cloudflare R2, Resend, Paystack, Flutterwave,
Google OAuth. Inside AWS: ECS Fargate, ECR, ALB + ACM, ElastiCache (Redis), Secrets Manager,
CloudWatch Logs, and a ClamAV task.

## 1. One-time setup

1. **Network.** Create a VPC with 2 public subnets (for the ALB) and 2 private subnets (for ECS tasks
   and ElastiCache), plus a NAT gateway so tasks can reach Supabase, Atlas, R2, Resend, Paystack and
   Google. Pick a region close to Nigeria: `eu-west-1` (Ireland) or `af-south-1` (Cape Town). Use the
   same region family as your Supabase project to keep latency low.
2. **ECR.** Create the repository `twual-api`.
3. **ElastiCache.** Create a Redis 7 cluster with in-transit encryption, in the private subnets. Its
   security group allows 6379 from the ECS task security group only. Use
   `REDIS_URL=rediss://<primary-endpoint>:6379/0`.
4. **ClamAV.** Run an ECS service `clamav` from `clamav/clamav:stable` (2 GB memory; it downloads
   signatures on start) with Service Connect or Cloud Map so the API reaches it as `clamav:3310`.
   Set `CLAMAV_HOST=clamav`.
5. **ALB.**
   - HTTPS listener on 443 with an ACM certificate for `api.twual.com`; redirect 80 to 443.
   - Target group on port 8000, health check `GET /api/v1/health/live`.
   - Set the idle timeout to 60s.
   - The ECS task security group accepts 8000 only from the ALB security group.
6. **DNS.** Point `api.twual.com` (a CNAME or alias) at the ALB.
7. **Secrets Manager.** Create one JSON secret, `twual/production`, with every value in
   `.env.example`, and reference each key from the task definitions (`secrets:` with `valueFrom`).
   Never bake secrets into the image.

### Required production values

```
APP_ENV=production
DATABASE_URL=postgresql://postgres.<ref>:<pw>@aws-0-<region>.pooler.supabase.com:6543/postgres?sslmode=require
MONGODB_URL=mongodb+srv://...
REDIS_URL=rediss://<elasticache-endpoint>:6379/0
JWT_SECRET=<64+ random chars: python -c "import secrets;print(secrets.token_urlsafe(64))">
FRONTEND_URL=https://twual.com
CORS_ORIGINS=https://twual.com,https://www.twual.com
PUBLIC_API_URL=https://api.twual.com
FORWARDED_ALLOW_IPS=<VPC CIDR, e.g. 10.0.0.0/16>
METRICS_TOKEN=<random>
ADMIN_EMAILS=<your email>
GOOGLE_CLIENT_ID=... GOOGLE_CLIENT_SECRET=...
PAYSTACK_SECRET_KEY=sk_live_... PAYSTACK_PUBLIC_KEY=pk_live_... PAYSTACK_PRO_PLAN_CODE=PLN_...
PAYSTACK_PRO_YEARLY_PLAN_CODE=PLN_...
# Optional, both or neither (needs Paystack USD approval):
PAYSTACK_PRO_USD_PLAN_CODE=PLN_... PAYSTACK_PRO_USD_YEARLY_PLAN_CODE=PLN_...
PAYSTACK_CALLBACK_URL=https://twual.com/app/billing/result
PAYSTACK_WEBHOOK_URL=https://api.twual.com/api/v1/billing/paystack/webhook
# Flutterwave (backup provider). Leave FLUTTERWAVE_SECRET_KEY empty to run on Paystack alone.
FLUTTERWAVE_SECRET_KEY=FLWSECK-... FLUTTERWAVE_PUBLIC_KEY=FLWPUBK-...
FLUTTERWAVE_SECRET_HASH=<openssl rand -hex 32>
FLUTTERWAVE_PRO_PLAN_ID=... FLUTTERWAVE_PRO_YEARLY_PLAN_ID=...
# Optional, both or neither:
FLUTTERWAVE_PRO_USD_PLAN_ID=... FLUTTERWAVE_PRO_USD_YEARLY_PLAN_ID=...
FLUTTERWAVE_CALLBACK_URL=https://twual.com/app/billing/result
PAYMENT_PROVIDERS=paystack,flutterwave   # checkout order: primary first, backup next
BILLING_COMPANY_NAME=Lumicoria          # "billed by" on both checkouts; the statement name
RESEND_API_KEY=re_...
RESEND_FROM_EMAIL=Twual <hello@twual.com>
RESEND_NOTIFICATIONS_FROM_EMAIL=Twual <notifications@notify.twual.com>
STORAGE_ENDPOINT_URL=https://<cloudflare-account-id>.r2.cloudflarestorage.com
STORAGE_REGION=auto
STORAGE_BUCKET=twual-private
STORAGE_PUBLIC_BUCKET=twual-public
STORAGE_PUBLIC_BASE_URL=https://media.twual.com
STORAGE_ACCESS_KEY=... STORAGE_SECRET_KEY=...
CLAMAV_HOST=clamav
MALWARE_SCANNING_REQUIRED=true
ERROR_TRACKING_DSN=<Sentry DSN>
BACKUPS_REQUIRED=true
```

The API refuses to start (`validate_production_config`) if any required value is missing or unsafe.
That's deliberate.

## 2. Third-party setup

- **Supabase.** Turn on PITR and daily backups. Use the transaction pooler (port 6543): the app turns
  off asyncpg prepared statements for it automatically. Run migrations through the same URL, or through
  the session pooler on 5432.
- **Cloudflare R2.**
  - `twual-private`: no public access. It holds CVs and verification evidence.
  - `twual-public`: enable public access via a custom domain, `media.twual.com`. It holds logos and
    banners.
  - Create an API token with Object Read & Write on both buckets.
  - Add a CORS rule on `twual-public` allowing GET from `https://twual.com`.
- **Resend.**
  - Add and verify the `twual.com` domain and the `notify.twual.com` subdomain.
  - Publish the SPF, DKIM (CNAME records) and DMARC records Resend shows. Start DMARC at
    `v=DMARC1; p=none; rua=mailto:dmarc@twual.com`, then move to `quarantine`.
  - Test by sending to `delivered@resend.dev`.
- **Google OAuth.** In Google Cloud Console, go to APIs & Services, then Credentials, and create an
  OAuth client ID (Web).
  - Authorised redirect URI: `https://api.twual.com/api/v1/auth/google/callback`.
  - Authorised JavaScript origin: `https://twual.com`.
  - Publish the consent screen (scopes: openid, email, profile).
- **Paystack** (needs CAC registration and KYC for live keys).
  - Create the Twual Pro plans and copy each `PLN_` code into its setting. The amounts must match
    the API's prices exactly (the API rejects payments below its price, and in the wrong currency):

    | Plan name | Currency | Amount | Interval | Setting |
    | --- | --- | --- | --- | --- |
    | Twual Pro | NGN | 999.00 | Monthly | `PAYSTACK_PRO_PLAN_CODE` (required) |
    | Twual Pro (yearly) | NGN | 11,389.00 | Annually | `PAYSTACK_PRO_YEARLY_PLAN_CODE` (required) |
    | Twual Pro USD | USD | 0.99 | Monthly | `PAYSTACK_PRO_USD_PLAN_CODE` (optional) |
    | Twual Pro USD (yearly) | USD | 11.29 | Annually | `PAYSTACK_PRO_USD_YEARLY_PLAN_CODE` (optional) |

    Yearly is 12 months less 5%. If you change a price, change the matching `PAYSTACK_PRO_*_AMOUNT`
    setting too (kobo or cents).
  - USD is optional: Paystack must first enable USD settlement for the business (request it from
    Paystack support; it needs a domiciliary account). Set both USD plan codes or neither; the API
    refuses to start with only one. Until they are set, the site hides the USD option.
  - Twual Pro AI ($5/month) is shown as "Coming soon" and has no Paystack plan; the API refuses to
    sell it.
  - Set the webhook URL to `https://api.twual.com/api/v1/billing/paystack/webhook` and the callback URL
    to `https://twual.com/app/billing/result`.
- **Flutterwave** (the backup provider; needs business KYC for live keys).
  - Dashboard → Payment plans: create one plan per price and copy each numeric plan id into its
    setting. Same amounts as Paystack, in major units:

    | Plan name | Currency | Amount | Interval | Setting |
    | --- | --- | --- | --- | --- |
    | Twual Pro | NGN | 999 | monthly | `FLUTTERWAVE_PRO_PLAN_ID` (required) |
    | Twual Pro (yearly) | NGN | 11389 | yearly | `FLUTTERWAVE_PRO_YEARLY_PLAN_ID` (required) |
    | Twual Pro USD | USD | 0.99 | monthly | `FLUTTERWAVE_PRO_USD_PLAN_ID` (optional) |
    | Twual Pro USD (yearly) | USD | 11.29 | yearly | `FLUTTERWAVE_PRO_USD_YEARLY_PLAN_ID` (optional) |

  - Settings → Webhooks: URL `https://api.twual.com/api/v1/billing/flutterwave/webhook`, a random
    secret hash (32+ characters) that you also put in `FLUTTERWAVE_SECRET_HASH`, and turn on
    "Enable webhook retries", "Receive webhook response in JSON format" and the charge and
    subscription events. The API checks the `verif-hash` header, then re-reads every charge from
    Flutterwave's verify endpoint before granting Pro, so a leaked hash alone cannot grant it.
  - Allow-list nothing: the API calls `api.flutterwave.com` over the NAT gateway like Paystack.
- **Choosing and switching providers.** `PAYMENT_PROVIDERS` is the checkout order. With both set,
  a checkout that fails on the first (timeout, 5xx, 429 or a rejected request) is retried on the
  second straight away, and after `PAYMENT_FAILOVER_THRESHOLD` consecutive failures the first is
  skipped for `PAYMENT_FAILOVER_COOLDOWN_SECONDS`. Subscriptions stay with the provider they were
  bought on: a provider's renewals, webhooks, cancellation and verification keep working while
  its secret key is set, even if it is removed from `PAYMENT_PROVIDERS`. To switch the primary,
  reorder the list and redeploy; never remove a provider's keys while it has active subscribers
  (admin → Operations → Payments shows the count).
- **Vercel (frontend).**
  - Set `VITE_API_URL=https://api.twual.com/api/v1` for Production and Preview. The build fails without
    it, on purpose.
  - Set `API_URL` (the same value) for the share-preview serverless functions.

## 3. Every release

```bash
aws ecr get-login-password | docker login --username AWS --password-stdin <acct>.dkr.ecr.<region>.amazonaws.com
docker build --platform linux/amd64 -t twual-api:$(git rev-parse --short HEAD) .
docker tag twual-api:<sha> <acct>.dkr.ecr.<region>.amazonaws.com/twual-api:<sha>
docker push <acct>.dkr.ecr.<region>.amazonaws.com/twual-api:<sha>

# 1. migrate (one-off task, same task definition, command ["migrate"]); wait for exit code 0
aws ecs run-task --cluster twual --launch-type FARGATE --task-definition twual-api:<rev> \
  --overrides '{"containerOverrides":[{"name":"api","command":["migrate"]}]}' --network-configuration ...
# 2. roll the services to the new task definition revision
aws ecs update-service --cluster twual --service twual-api --task-definition twual-api:<rev>
aws ecs update-service --cluster twual --service twual-worker --task-definition twual-worker:<rev>
aws ecs update-service --cluster twual --service twual-beat --task-definition twual-beat:<rev>
```

Task sizing to start with:

| Service | CPU / memory | Environment |
|---|---|---|
| api | 0.5 vCPU / 1 GB | `WEB_CONCURRENCY=2` |
| worker | 0.5 vCPU / 1 GB | `CELERY_CONCURRENCY=2` |
| beat | 0.25 vCPU / 0.5 GB | — |

**Never run more than one beat task.** Use deployment `minimumHealthyPercent=0`, `maximumPercent=100`
for the beat service.

First admin: run a one-off task with command `["create-admin", "--email", "you@twual.com"]`, or put your
email in `ADMIN_EMAILS` and sign in with a verified email.

## 4. Smoke test after deploy

1. `curl https://api.twual.com/api/v1/health/ready` returns every dependency `ok`.
2. Sign up on https://twual.com/app. The verification email arrives (check the Resend dashboard), and
   the verify link works.
3. Sign in with Google.
4. In the admin console (`/admin/operations`): sync the Google Sheet, approve opportunities, and check
   they appear on The Line.
5. Open a share link in a private window: it shows only that opportunity.
6. Reels: submit a YouTube URL as a verified org. It auto-publishes and plays on `/reels`, and the
   admin "Live now" panel shows you watching.
7. Paystack and Flutterwave test modes, each as the first entry in `PAYMENT_PROVIDERS` in turn: a
   checkout grants Pro, the webhook shows as processed in admin → Operations → Payments, and
   cancelling works. Then set a wrong `PAYSTACK_SECRET_KEY` on staging and check that a checkout
   still opens on Flutterwave.
8. `curl -H "Authorization: Bearer $METRICS_TOKEN" https://api.twual.com/api/v1/metrics` returns
   metrics. Without the token it returns 401 or 404.

## 5. Monitoring

- **CloudWatch Logs:** one log group per service, JSON lines.
- **Alarms:**
  - ALB 5xx above 1% for 5 minutes;
  - target unhealthy hosts above 0;
  - api CPU above 80%;
  - the worker task not running;
  - the beat task count not equal to 1.
- **Sentry** via `ERROR_TRACKING_DSN`.
- **Uptime check** on `/api/v1/health/ready` from an external monitor (UptimeRobot, Better Stack).
- **Backups:** schedule `scripts/publish_backup_manifest.py` after Supabase's daily backup.
  `/admin/operations` turns red when the manifest is older than `BACKUP_MAX_AGE_HOURS`.
