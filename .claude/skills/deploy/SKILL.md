---
name: deploy
description: Deploy ai-helpdesk to production, the Docker Compose stack on this machine. Rebuilds only the named services from a clean export of a commit on main, keeps a rollback tag, and verifies that port 80 still reaches the customer instance. Only runs when the user invokes it.
disable-model-invocation: true
argument-hint: "<staff|customer|frontend|sql-agent ...> [commit, default origin/main]"
---

# Deploy to production

Requested: $ARGUMENTS

Typing this command is the go-ahead for the services it names, at the commit it names or otherwise the tip of `origin/main`. If it names no services, or anything is unclear, ask before you change anything.

Production shares its checkout with development, so what's checked out affects what runs: Compose reads `docker-compose.yml` and the gitignored env files from it, and containers bind-mount `deploy/` from it. Images, though, always come from a clean export, because the checkout can hold other sessions' uncommitted work.

Docker and the loopback ports aren't reachable from the sandbox, so run these commands outside it. Builds take minutes, so run them in the background. Shell variables don't carry over between commands, so set `ROOT`, `SCRIPTS`, `SHA` and `EXPORT` again as needed.

| Say | Compose service | Container | Image | Port |
|---|---|---|---|---|
| staff | `ai-helpdesk` | `ai-helpdesk-app` | `ai-helpdesk-ai-helpdesk` | 127.0.0.1:8080 |
| customer | `ai-helpdesk-customer` | `ai-helpdesk-customer` | `ai-helpdesk-ai-helpdesk-customer` | 127.0.0.1:8081, and :80 through nginx |
| frontend | `frontend` | `ai-helpdesk-frontend` | `ai-helpdesk-frontend` | 127.0.0.1:5174 |
| sql-agent | `sql-agent` | `ai-helpdesk-sql-agent` | `ai-helpdesk-sql-agent` | none: only on `sql-net`, reached as `http://sql-agent:8000` |

The console's data pages call `/sql-api/`. The console's nginx passes that to the staff instance's data gateway (`backend/app/api/staff_sql.py`), which needs a signed-in employee and then calls the SQL Agent with a key of its own. For reads it uses `SQL_AGENT_API_KEY` from `backend/.env` (`caller: ai-helpdesk`, the same key delegation uses). For the admin operations it uses the `caller: console` key from `deploy/secrets/sql_agent_keys.json`, kept by itself in `deploy/secrets/console/sql_agent_key` (gitignored, 0600) and mounted read-only into the staff container. Neither the browser nor the frontend container holds a key. `verify.sh` checks that `/sql-api` refuses a request without a session, that it recognizes the signed-in verification account and the SQL Agent accepts the gateway's key, that each of the staff instance's two keys maps to the caller it should, that the admin key is in neither the page nor the JS bundle, and that neither key comes back in the `/sql-api` response. That last comparison runs inside the staff container, so the keys never leave it. It matters most for the read key, because `whoami` is a read route and goes out with that one.

The SQL Agent publishes no host port on purpose. A published port would let any container reach it through `host.docker.internal`, which undoes the network isolation. Reach it with `docker exec ai-helpdesk-sql-agent …`. Its state (audit, runs, conversation memory, the model connection saved from the console) lives in the `sql-agent-state` volume, and an image rollback leaves that volume as it is.

## The verification account

Since 2026-11-09 the staff instance and the console's `/api` and `/sql-api` need an employee session. To still check the staff instance's config and what the console gets through to, `verify.sh` signs in with an employee account kept only for this. Without that account, the checks that need a session print `skip` and the run exits 2: nothing failed, but not everything was verified. Those checks are the staff instance's config, the console's `/api`, and the two `/sql-api` checks: whoami, and the key-leak scan of its response. The last line says how many went unverified. Exit 1 means a check failed, and a failed sign-in when the account file exists counts as one. `VERIFY_ALLOW_SKIP=1` makes a run with skips exit 0. Set it only when the user has agreed to go on without those checks.

The user sets it up once, and only the user does:

1. In the console, under 员工账号管理, create an account with the 员工 role and a password of at least 14 characters, for example `deploy-verify`. It needs no other role.
2. In their own terminal, run `"$SCRIPTS/save_verify_login.sh"`. It asks for the login and, without echoing, the password, and writes `deploy/secrets/verify/staff_login.json` (gitignored, 0600). Run it again after changing the password.

Don't create the account, type or pass in the password, or read that file for the user. `verify.sh` sends the file unchanged as the sign-in request body, keeps the session in a 0700 temporary directory, and prints neither.

Each run signs in once and signs out at the end. In the staff database that adds two audit entries (`login` and `logout_all_sessions`), counts one sign-in against the rate limit, creates a session row that the sign-out removes, and bumps the account's `auth_version`. Nothing else is written. Signing out ends every session of the account, so run one `verify.sh` at a time: of two overlapping runs, the one that finishes later fails with 401. The file is backed up with the rest of `deploy/`.

## 1. Check before touching anything

```bash
ROOT="$(git worktree list --porcelain | sed -n '1s/^worktree //p')"   # the main checkout
SCRIPTS="$ROOT/.claude/skills/deploy/scripts"
git -C "$ROOT" fetch origin
git -C "$ROOT" status -sb
SHA="$(git -C "$ROOT" rev-parse --short origin/main)"   # or the commit the user named
git -C "$ROOT" merge-base --is-ancestor "$SHA" origin/main
gh api "repos/heyemlee/ai-helpdesk/commits/$SHA/check-runs" --jq '.check_runs[] | [.name, .conclusion] | @tsv'
```

Stop and ask if any of these is off:

- **The commit isn't on `origin/main`, or its CI isn't all `success`.** Don't deploy something the required checks haven't passed.
- **The checkout isn't on `main`, is dirty, or is behind.** Don't switch branches or pull on your own: on 2026-10-21 nginx restarted while the checkout was on a feature branch and loaded that branch's config. Once you have the go-ahead to pull, note that if the pull changes `deploy/nginx/nginx.conf`, the file's single-file bind mount goes stale inside the container, and nginx needs a restart in step 4.
- **`"$SCRIPTS/verify.sh"` doesn't exit 0 now.** A deploy on top of an existing failure (exit 1) makes both harder to read. Exit 2 means the checks that need the verification account were skipped, so the staff side can't be verified after the deploy either: ask whether to set the account up first or go on without those checks.

Save the environment fingerprint for step 4:

```bash
"$SCRIPTS/env_snapshot.sh" > "$TMPDIR/env-before.txt"
```

## 2. Tag rollback points, then build

Tag first, because the build moves `:latest`. Only tag and build the services in scope.

```bash
docker tag ai-helpdesk-ai-helpdesk:latest "ai-helpdesk-ai-helpdesk:before-$SHA"                     # staff
docker tag ai-helpdesk-ai-helpdesk-customer:latest "ai-helpdesk-ai-helpdesk-customer:before-$SHA"   # customer
docker tag ai-helpdesk-frontend:latest "ai-helpdesk-frontend:before-$SHA"                           # frontend
docker tag ai-helpdesk-sql-agent:latest "ai-helpdesk-sql-agent:before-$SHA"                         # sql-agent

EXPORT="$(mktemp -d "$TMPDIR/aihd-deploy.XXXXXX")"
git -C "$ROOT" archive "$SHA" | tar -xf - -C "$EXPORT"

# Both backends, one image. Drop a -t if only one of them is in scope.
docker build --target production --build-arg AI_HELPDESK_RELEASE="$SHA" \
  -t ai-helpdesk-ai-helpdesk:latest -t ai-helpdesk-ai-helpdesk-customer:latest "$EXPORT/backend"

docker build --target production -t ai-helpdesk-frontend:latest "$EXPORT/frontend"

docker build -f "$EXPORT/ai-sql-agent/deploy/Dockerfile" --build-arg AI_SQL_RELEASE="$SHA" \
  -t ai-helpdesk-sql-agent:latest "$EXPORT/ai-sql-agent"
```

Build with `docker build`, not `docker compose build`, from the export. The export has no env files, and `AI_HELPDESK_RELEASE` (`AI_SQL_RELEASE` for the SQL Agent) records which commit is running.

## 3. Recreate only the named services

Run the dry run first. It should show `Recreate` for the named services and nothing else.

```bash
docker compose --project-directory "$ROOT" -f "$ROOT/docker-compose.yml" -p ai-helpdesk \
  up -d --no-deps --no-build --wait --dry-run <services>

docker compose --project-directory "$ROOT" -f "$ROOT/docker-compose.yml" -p ai-helpdesk \
  up -d --no-deps --no-build --wait <services>
```

Always name the services. A bare `up -d` also recreates any other service whose definition has drifted, which restarts it for no reason. For the same reason, don't use `scripts/docker-deploy.sh build`, `start` or `restart` on production: they build from the checkout and act on every service.

Two things about the SQL Agent's network, `sql-net`:

- The console is only on `sql-net`, and it finds the staff instance there. If the staff instance isn't on `sql-net` yet, recreate it before the frontend, or the console can't reach it.
- If the repository-root `.env` sets `AI_HELPDESK_SQL_AGENT_URL`, the staff instance delegates to that address instead of `http://sql-agent:8000`. That's only for a switch-over; outside one it should be unset.

## 4. Verify

Don't skip this, and don't stop at `--wait` succeeding. Containers can be healthy while traffic goes to the wrong one.

```bash
"$SCRIPTS/verify.sh"

"$SCRIPTS/env_snapshot.sh" > "$TMPDIR/env-after.txt"
diff "$TMPDIR/env-before.txt" "$TMPDIR/env-after.txt"

docker logs --since 10m <container> 2>&1 | grep -E 'Traceback|ERROR'
```

- `verify.sh` must exit 0, and it must print the new release for the services you deployed. Exit 2 means nothing failed, but the checks that need the verification account were skipped, so the staff instance's config and the console's `/api` and `/sql-api` weren't verified. Count that as a pass only if the user agreed to go without those checks, and name them in the report. Besides the instances, it checks the SQL Agent's `/readyz`, that it rejects a request without a key, which caller each of the staff instance's two keys maps to, and the network isolation: no published port on the SQL Agent, which containers sit on `sql-net`, and that a throwaway container on the customer instance's network can't reach `sql-agent:8000` or `host.docker.internal:8000`. It never execs into the customer container. Its first check is that :80 reaches the customer instance. If only that fails, wait 15 seconds and run it again, since nginx re-resolves the container's address every 10 seconds. If it still fails, check that the checkout is on `main`, then run `docker restart ai-helpdesk-nginx`. `nginx -s reload` isn't enough, because the bind-mounted config can be stale.
- The env diff should show only `AI_HELPDESK_RELEASE` on the backends you deployed, and `AI_SQL_RELEASE` on the SQL Agent. Anything else is a config change nobody asked for, so report it.
- The logs should have no `Traceback` or `ERROR` from this startup.

`verify.sh` makes no model calls and, apart from the verification account's sign-in and sign-out, writes nothing. A real chat smoke test spends money and writes to production's logs, so run one only if the user asks.

If everything passes, remove the export with `rm -rf "$EXPORT"`.

## Roll back

If verification fails and a quick look doesn't explain it, roll back first and investigate afterwards. Customers are on :80. Move `:latest` back for the services in scope, recreate, and verify again:

```bash
docker tag "ai-helpdesk-ai-helpdesk:before-$SHA" ai-helpdesk-ai-helpdesk:latest
docker tag "ai-helpdesk-ai-helpdesk-customer:before-$SHA" ai-helpdesk-ai-helpdesk-customer:latest
docker tag "ai-helpdesk-frontend:before-$SHA" ai-helpdesk-frontend:latest
docker tag "ai-helpdesk-sql-agent:before-$SHA" ai-helpdesk-sql-agent:latest

docker compose --project-directory "$ROOT" -f "$ROOT/docker-compose.yml" -p ai-helpdesk \
  up -d --no-deps --no-build --wait <services>

"$SCRIPTS/verify.sh"
```

Rolling back the SQL Agent's image keeps its state volume as it is.

Keep rollback tags until the user says to remove them.

## Report

Say which services now run which commit, give the rollback tags, and state the `verify.sh` result, naming any skipped checks, and the env diff. If something failed or you rolled back, lead with that.
