# Deploying the API on AWS Lightsail

One Ubuntu server runs everything in Docker (`docker-compose.prod.yml`): Caddy (HTTPS for
api.twual.com), the API, the Celery worker and beat, Redis and ClamAV. Postgres (Supabase), MongoDB
(Atlas), files (Cloudflare R2) and email (Resend) are managed services. Settings come from
`.env.production` on the server: never committed, and excluded from the Docker image by
`.dockerignore`. Fill and check it first with `scripts/check_env.py`.

(`docs/deploy-aws.md` describes the larger ECS Fargate setup, if Twual outgrows one server.)

## 1. Create the Lightsail server

1. lightsail.aws.amazon.com → **Create instance**.
   - Region **Ireland (eu-west-1)**, same as Supabase.
   - Platform **Linux/Unix**, blueprint **OS Only → Ubuntu 24.04 LTS**.
   - Plan: **4 GB RAM, 2 vCPUs** (about $24/month). Less is not enough with the virus scanner.
   - Name `twual-api` → **Create instance**.
2. **Networking** tab of the instance:
   - **Create static IP** → attach it to `twual-api`. Note the IP.
   - IPv4 firewall: keep **SSH 22** (click it → restrict to your own IP if you can), add **HTTPS 443**
     and keep **HTTP 80** (needed to get the certificate). Nothing else.
3. Download the SSH key: **Account → SSH keys → Download** the default key for Ireland
   (`LightsailDefaultKey-eu-west-1.pem`), then on your laptop:
   ```bash
   chmod 600 ~/Downloads/LightsailDefaultKey-eu-west-1.pem
   ssh -i ~/Downloads/LightsailDefaultKey-eu-west-1.pem ubuntu@<static-ip>
   ```
4. On the server, install Docker and add 2 GB of swap:
   ```bash
   sudo apt update && sudo apt -y upgrade
   curl -fsSL https://get.docker.com | sudo sh
   sudo usermod -aG docker ubuntu
   sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
   echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
   exit
   ```
   Log in again (the `ssh` command above) so the Docker group applies.
5. Let the server read the backend repo (read-only deploy key):
   ```bash
   ssh-keygen -t ed25519 -f ~/.ssh/github_twual -N ""
   cat ~/.ssh/github_twual.pub
   ```
   GitHub → `Victorasuquo/twual-backend` → **Settings → Deploy keys → Add deploy key** → paste it,
   title `lightsail`, leave **Allow write access** unticked → Add. Then on the server:
   ```bash
   printf 'Host github.com\n  IdentityFile ~/.ssh/github_twual\n' >> ~/.ssh/config
   git clone git@github.com:Victorasuquo/twual-backend.git
   ```
6. Allow the server into your databases (use the static IP):
   - **MongoDB Atlas → Network Access → Add IP Address** → `<static-ip>`.
   - Supabase: nothing needed (only if you turned on Network Restrictions, add the IP there).

## 2. DNS: point api.twual.com at the server

Where twual.com's DNS is managed (Cloudflare after step 1): add a record
**Type A, Name `api`, Value `<static-ip>`, Proxy DNS only (grey cloud)**. Check from your laptop:
```bash
dig +short api.twual.com     # must print the static IP
```

## 3. Start Twual on the server

1. Copy the settings file from your laptop (run this **on your laptop**, not on the server):
   ```bash
   scp -i ~/Downloads/LightsailDefaultKey-eu-west-1.pem twual-backend/.env.production ubuntu@<static-ip>:~/twual-backend/.env.production
   ```
2. On the server:
   ```bash
   cd ~/twual-backend
   chmod 600 .env.production
   docker compose -f docker-compose.prod.yml up -d --build
   docker compose -f docker-compose.prod.yml ps
   docker compose -f docker-compose.prod.yml logs migrate     # should end without errors: tables created
   ```
3. Wait 3 to 5 minutes (ClamAV loads its virus database and Caddy gets the HTTPS certificate), then:
   ```bash
   curl -s https://api.twual.com/api/v1/health/ready
   ```
   Every service should say ok. If one does not, run
   `docker compose -f docker-compose.prod.yml logs --tail 100 api` and send Claude the output.

## Running the server day to day

All commands on the server, in `~/twual-backend`:

| Task | Command |
|---|---|
| Deploy new code | `git pull && docker compose -f docker-compose.prod.yml up -d --build` (migrations run first, automatically) |
| After editing `.env.production` | `docker compose -f docker-compose.prod.yml up -d --force-recreate api worker beat` |
| Status | `docker compose -f docker-compose.prod.yml ps` |
| Logs | `docker compose -f docker-compose.prod.yml logs -f --tail 100 api` (or `worker`, `beat`, `caddy`) |
| Make someone admin | `docker compose -f docker-compose.prod.yml run --rm api create-admin --email <email>` |
| Restart everything | `docker compose -f docker-compose.prod.yml restart` |

Backups: the data lives in Supabase (daily backups on the Pro plan), Atlas and R2, not on the server.
A Lightsail snapshot (**Snapshots → Create snapshot**) before big changes is still a good habit.
