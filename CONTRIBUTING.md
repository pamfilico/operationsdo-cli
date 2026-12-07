# Contributing

```bash
python3 -m venv .venv && .venv/bin/pip install -e . pytest
.venv/bin/python -m pytest -q      # the whole suite; no network, no cloud account needed
```

- Tests never touch the network: SSH, HTTP and `docker` are faked. Add one for every new command
  or option, pinning what it SENDS (method, URL, body) and what it prints.
- Commands talk to operations.do only through the
  [operationsdo SDK](https://github.com/pamfilico/operationsdo-sdk-python); do not add a second HTTP
  client.
- Never print a secret. Values whose key looks secret are masked; keep it that way.
- Examples use placeholder names (`<app>`, `shopapp`, `example.com`), never real deployments.
- Keep commits small and the CHANGELOG current.

## Releasing

**Push to GitLab only. GitLab pushes to GitHub.** The public GitHub repo is a copy that GitLab CI writes on every
version tag; never push, tag or commit there yourself. If this release needs a new SDK, release the SDK first and
wait until its tag is on GitHub: `pyproject.toml` installs it from there.

A release is a version tag pushed to GitLab; CI does the rest.

1. Bump `version` in `pyproject.toml` and add the CHANGELOG entry (same commit).
2. Check the public snapshot before tagging: `scripts/publish-github.sh --dry-run` must end in
   `scan clean` (it refuses secrets, public IPs and internal project names — keep examples generic).
3. Push `master`, then the tag:
   ```bash
   git push origin master
   git tag v0.45.0 && git push origin v0.45.0
   ```
4. The tag pipeline runs `test`, then `publish` (the GitLab package registry the fleet's CI installs
   from) and `publish:github` (a clean, history-free snapshot to https://github.com/pamfilico/operationsdo-cli,
   tagged the same).
5. Verify the install people use:
   ```bash
   pipx install --force "git+https://github.com/pamfilico/operationsdo-cli.git@v0.45.0"
   ```

`publish:github` uses the `GITHUB_DEPLOY_KEY` file variable (an SSH key with write access to the
GitHub repo; set it with `operationsdo -c .operationsdorc gitlab vars set GITHUB_DEPLOY_KEY --file
--no-protected --raw --no-masked --stdin < key`). If the job is missing from a tag pipeline, the
variable is missing; if it fails with `error in libcrypto`, the key was stored without its final
newline (fixed in 0.45.1). Re-running a tag pipeline is safe: the registry upload skips an existing
version and the GitHub step exits when the tag is already there. Do not run `scripts/publish-github.sh`
by hand as part of a release — a tag push is the whole release.
Never push to the GitHub repo directly — it holds snapshots, not history.

## Workflow: branch, merge, release

The private repo on GitLab (`operationsdo/operationsdo-cli`, default branch `master`) is the source.
GitHub (`pamfilico/operationsdo-cli`) only ever receives release snapshots, made by CI.

1. **Branch in a worktree** so parallel work never shares a checkout:
   `git worktree add ../operationsdo-cli-wt-<topic> -b feat/<topic> origin/master`.
   What those folders are and when to delete them: [Worktrees](#worktrees-the-operationsdo-cli-wt--folders).
2. **Change + test.** Every new command or option gets a test (above). `python -m pytest -q` must pass.
3. **Merge to master** (fast-forward or merge commit) and push: `git push origin master`. CI runs the
   tests on every push.
4. **Release:** bump `version` in `pyproject.toml`, add a `CHANGELOG.md` entry, commit on master, then
   `git tag vX.Y.Z && git push origin master vX.Y.Z`. On the tag, CI checks the tag equals the
   pyproject version, publishes to the GitLab package registry, and `scripts/publish-github.sh`
   pushes a clean snapshot (no history, no `.todos`/`docs/AUDIT`/CI files) to GitHub, tagged the same.
5. **Install it:** `operationsdo update` (the latest GitHub tag), or `operationsdo update --version vX.Y.Z`.
   Before the release reaches GitHub: `pipx install --force <path to the checkout>`.

**The public snapshot is scanned and refused** when it contains a private project or host name
(`PRIVATE_NAMES` in `scripts/publish-github.sh`) or a public IP address. Examples, tests, help texts
and the CHANGELOG use placeholders (`web`, `scraper`, `shopapp`, `example.com`, 198.51.100.0/24).
Run `scripts/publish-github.sh --dry-run` on a clean tree after tagging to check before pushing.

## Worktrees: the `operationsdo-cli-wt-*` folders

`wt` = git **worktree**: a second folder of this same repo with another branch checked out. It is not a clone, a
fork or a separate project: all of them share the `.git` of `operationsdo-cli/`. One is made per change, so two
sessions can work at once without switching each other's branch. `operationsdo-cli/` is the main one, on `master`.
Older ones may lack the `wt-` part of the name (`operationsdo-cli-<topic>`); `git worktree list` shows them all.

They are temporary: once the branch is in `master` the folder holds nothing new, so delete it after the release.

```bash
git worktree list                                             # every folder and its branch
git -C ../operationsdo-cli-wt-<topic> status --short          # must be empty
git log --oneline origin/master..<branch>                     # must be empty: all of it is in master
git worktree remove ../operationsdo-cli-wt-<topic> && git branch -d <branch>
```

Never `rm -rf` one (git keeps listing it; `git worktree prune` cleans that up). `git worktree remove` refuses a
folder with uncommitted files, but it deletes **ignored** ones (a local `.operationsdorc`, a `.venv`) without asking:
look first with `git -C <folder> status --short --ignored`.
