# Runbook: a Next.js build OOMs and takes the droplet with it

**Incident 2026-08-31, adsapp-prod.** Three pipelines failed and production was
unreachable for ~40 minutes. Worth writing down because every symptom pointed away from
the actual cause, and the obvious remedy (buy a bigger droplet) would not have fixed it.

## What it looks like

- `build:frontend` fails with `failure_reason=no_updates_running`, after ~34 minutes.
- The job trace simply **stops** mid-build, at `Creating an optimized production build`.
  No error, no stack, no "killed" message.
- If it took the box with it: SSH hangs at **`Error reading SSH protocol banner`**, every
  site times out, and the DigitalOcean API still reports the droplet **`active`**.

## The cause

`next build --turbopack` is SIGKILLed (**exit 137**) because it exhausts **Node's own
default heap**, which on an 8 GB host is about **2 GB** — regardless of how much of that
host is free. Measured on adsapp-prod at the time: **5,238 MB available** and the
build still died with 3 GB of it untouched.

Reproduce it locally in the same image, which is the fastest way to confirm:

```bash
docker exec <frontend-container> sh -c "cd /app/core && pnpm build"          # exit 137
docker exec -e NODE_OPTIONS=--max-old-space-size=4096 <c> sh -c "…pnpm build" # clean
```

The **outage** on top of the failure is a second effect: with runner `concurrent = 2`,
two of these run at once on the production host's Docker daemon, thrash swap, and drive
**load average to 163 on two cores**. At that load sshd cannot complete a banner exchange
and Caddy stops answering — the box is alive but useless.

And a third: **cancelling the pipeline does not stop the build.** GitLab marked the job
failed, but the `runner-…-build` container was still running 38 minutes later, still
burning both cores. It has to be killed by hand.

## The fix

1. **Set the heap explicitly in the Dockerfile build stage** — this is the actual fix:

   ```dockerfile
   ENV NODE_OPTIONS=--max-old-space-size=4096
   RUN pnpm build
   ```

2. **`concurrent = 1`** in the rc's `[runner]` section, applied with
   `operationsdo -c <rc> -t production gitlab runner configure`. Prod uses ~2.7 GB of 7.9 GB, so **one**
   4 GB build fits and two do not. Wall-clock is worth far less than prod staying up —
   and with both cores to itself a single build is not much slower anyway.

3. **A job timeout** on the build template, so a wedged build fails the pipeline instead
   of holding the box:

   ```yaml
   .docker-build:
     timeout: 20 minutes
   ```

## Do NOT just upgrade the droplet

It is the intuitive move and it does not fix the failure. The ceiling is Node's default
heap, not free memory: the box already had 5.2 GB free when the build died. You would
have to go to a **16 GB** droplet purely to nudge Node's auto-default to ~4 GB — paying
for RAM to avoid a one-line `ENV`. Upgrade for headroom and wall-clock if you want, but
set `NODE_OPTIONS` either way.

## Recovery, when it has already happened

```bash
operationsdo -c <rc> api-droplets list          # confirm the droplet is 'active' — a load
                                       # problem, not a dead box. Do not power-cycle yet.
ssh root@<ip> "uptime; free -m; df -h /"   # load 100+, memory and disk usually FINE
ssh root@<ip> "docker ps | grep runner-"   # the orphaned build container
ssh root@<ip> "docker ps --format '{{.ID}} {{.Names}}' | grep -E 'runner-.*(build|helper|svc)' \
                 | awk '{print \$1}' | xargs -r docker kill"
```

Service returns within seconds. A reboot is not needed and risks more than it solves.

**`operationsdo api droplets` needs `OPERATIONS_API_URL` pointing at `https://api.operations.do`.**
If the rc still points at `http://localhost:7010` (the local operations.do backend), every
`api-*` command dies with connection refused — which is exactly when you need it least.

## Prevention

Verify the production build locally before pushing; dev mode will not catch this:

```bash
DOCKER_BUILDKIT=1 docker build --platform linux/amd64 -f frontends/core/Dockerfile frontends
```

Note that running `pnpm build` inside a *dev* container reports a misleading
`TypeError: Cannot read properties of null (reading 'useContext')` at prerender — that is
the container's `NODE_ENV=development`, not a code fault. Pass `NODE_ENV=production`.

Longer term the build does not belong on the box serving production at all: `ops
build-push` builds the amd64 image on a workstation and pushes to the registry, leaving
the droplet to only ever pull. See `docs/todos/shared-runner-pool.md`.
