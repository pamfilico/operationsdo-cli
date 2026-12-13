# `operationsdo suite sync` — sub-app rcs, their keys and rotation in one command

**Status:** proposal (2026-12-04). Nothing built. Written after doing every step below by hand for
financials_monorepo (suite `financials`, sub-apps `app-a` and `app-b`); the owner asked that
this be the last time.

## Why

A suite repo (one droplet, several apps) needs, per sub-app, a real gitignored rc with a key that sees
only that sub-app, plus rotation sections in the suite rc, and all of it stored in operations.do. Today
that is eleven manual steps across three tools, and four of them are easy to get wrong:

| # | What was done by hand (financials, 2026-12-04) | Tool | What went wrong / was fragile |
|---|---|---|---|
| 1 | `operationsdo health rc` → "real rc — only the .example exists" for both sub-apps | CLI | It says what is missing, not how to make it. It also **submitted** two reports to operations.do although only a look was wanted (`--no-submit` is opt-out). |
| 2 | Find the parent slug: the suite rc's `[app]` says `client = financials-suite`, `parent = financials` | reading | `financials-suite` is itself a child of `financials`; nothing says which slug a sub-app hangs from. |
| 3 | `internal_call.sh GET /health`, then `POST /clients/suite` (find-or-create) | codespec skill script, SSH into the prod container | Lives outside the CLI; needs `keys/operationsdo-prod.pem` from the ops repo. |
| 4 | `POST /clients/sub-app {parent, slug, issue_key}` per app → JSON with the key, to a 0700 scratch dir | same | Each re-run mints ANOTHER active key; nothing revokes the previous one. |
| 5 | Python: copy `<app>.operationsdorc.example` → `<app>.operationsdorc`, inject `OPERATIONS_API_URL/CLIENT_ID/API_KEY` under `[DEFAULT]`, chmod 600, delete the JSON | ad-hoc script | The key must never reach the screen; easy to leak with one `cat`. |
| 6 | `operationsdo -c <app>.operationsdorc client tree` → shows only the sub-app | CLI | Fine. |
| 7 | Add `[rotation:base64url32]` to the suite rc **and** its `.example` | editor | Only ONE section per method is allowed, so both apps' `NEXTAUTH_SECRET_*` share one run (rotating one signs everyone out of both apps). |
| 8 | Decide on `[rotation:smtp2go]` | comparing values in Python | The apps send as two different SMTP2GO users; one smtp2go section rotates one user, so **neither** could be declared. |
| 9 | `client status <slug> --rc <path>` ×3 → all DIVERGED | CLI | SLUG and `--rc` are required although the rc's `[app] client` already says both. |
| 10 | `client pull <slug> --stdout` → diff KEY NAMES against local, to see what a push would drop | ad-hoc script | No built-in way to see *what* differs without printing values. Here the push dropped the suite's old `[development]`/`[prod-local]` and the sub-apps' old deployable rcs (one still holding a `GITLAB_TOKEN`). Right this time, but nothing showed it before pushing. |
| 11 | `client push <slug> --rc <path> --yes` ×3, then `client status` → in sync | CLI | "8 item(s) removed" is reported after the fact. |

Also found on the way: `financials_monorepo.operationsdorc.bak.<ts>` (a full copy with production secrets)
was mode **644**. Whatever wrote it should write 600.

## UX

```bash
operationsdo suite sync                    # from a suite repo: plan only (default), prints nothing secret
operationsdo suite sync --apply            # do it
operationsdo suite sync --apply --only app-a
```

`suite sync` reads `devops/operationsdo/*.operationsdorc{,.example}` and the suite rc (`[app] role = suite`
or the rc whose `[app] client` is the parent of the others), then, per sub-app:

1. **Parent.** The sub-apps' `[app] parent` (must agree; else stop and name them).
2. **Client.** `POST /internal/clients/sub-app` without `issue_key` → exists / created (find-or-create, as the
   route already does). Slug clash → stop with the route's 409 message.
3. **Real rc.** Missing → created from the `.example`, 0600. Present → left as is except step 4.
4. **Key.** The rc has a working `OPERATIONS_API_KEY` that sees exactly this client (`GET /clients` returns
   only it) → keep. Otherwise mint one (`issue_key`), write it in place, and **revoke the key it replaced**
   (new internal route `POST /internal/clients/<slug>/keys/<id>/revoke`, see Backend). The value goes from the
   HTTP response to the file; it is never echoed, logged or passed on argv.
5. **Rotation.** For each `[production]` key matching the fleet's known secrets (`NEXTAUTH_SECRET*`,
   `SMTP_PASSWORD*` + `EMAIL_SERVER_PASSWORD*` with an smtp2go `SMTP_HOST`), propose the section; with
   `--apply` write it into the suite rc and its `.example` (names only).
6. **Store.** `client status` for each rc; diverged → show the **key-name diff** (only-stored / only-local
   per section, never values), then push. A push that would drop a key other than ones this run replaced
   asks first (`--yes` to skip).

The plan output is a table: sub-app · client (exists/create) · rc (ok/create) · key (ok/mint+revoke) ·
rotation (sections to add) · store (in sync / push: +n −m keys).

## Smaller CLI changes (each useful on its own)

- `client status` / `client push` / `client pull`: SLUG defaults to the rc's `[app] client`, `--rc` to `-c`.
- `client diff [SLUG]`: key-name diff local vs stored, by section (what step 10 did by hand).
- `health rc`: `--submit` opt-in instead of `--no-submit` opt-out; the "only the .example exists" warning
  names `operationsdo suite sync --apply`; no `[development]`/`[prod-local]` warning on a `role = suite` rc
  whose sub-app rcs declare them.
- Rotation (**built in 0.70.0**): **named instances** of a method, `[rotation:smtp2go:app-a]`,
  `[rotation:base64url32:app-b]`, so two apps on one suite rotate independently and two SMTP2GO users
  can both be declared. `section_for` matches by key as today; the name after the second `:` is only a
  label (ledger entries carry it).
- Every rc backup the CLI writes (`*.operationsdorc.bak.*`) is created 0600; `health rc` warns on any rc or
  backup readable by group/other.

## Backend (operations.do)

- Revoke a sub-app key from inside the container, as `/internal/clients/sub-app` mints them:
  `POST /internal/clients/<slug>/keys/<key_id>/revoke` (internal secret, 404 at the edge). The mint response
  already carries the key id.
- How the CLI reaches the internal routes: today only `codespec/.claude/skills/ops-register-suite/internal_call.sh`
  (SSH to the operations.do droplet, `docker exec operationsdo_backend` → `localhost:5000` with the container's
  own `INTERNAL_API_SECRET`). Move that into the CLI as `operations/internal.py`, using the same ssh key
  lookup as `operationsdo admin token` (0.56). Nothing new is exposed at the edge.

## Pitfalls

- **Key sprawl.** Today every `issue_key` call leaves the old key active. Step 4 must revoke, and a
  `--dry-run` must not mint.
- **Pushing drops things.** The stored copy can hold sections the local rc lost (financials: the suite's old
  run sections). The diff-then-confirm in step 6 is the guard; never push silently when keys would vanish.
- **Shared rotation blast radius.** Until named instances exist, one `[rotation:base64url32]` per suite signs
  out every app in it. The written section's comment says so.
- **Not the deploy rc.** Sub-app rcs are `DEPLOYMENT = none`; `suite sync` never touches `[production]` values,
  only `[DEFAULT]` operations keys and the rotation sections.

## Done when

- On a copy of financials_monorepo with both real sub-app rcs deleted, `operationsdo suite sync --apply`
  recreates them (0600), each key sees only its client, the previous keys are revoked (ledger shows it), and a
  second run prints "nothing to do" and mints nothing.
- `client status` with no arguments works from `-c <rc>`.
- `[rotation:smtp2go:app-a]` and `[rotation:smtp2go:app-b]` parse, and `secrets list` shows both.
- `health rc` without flags submits nothing.
