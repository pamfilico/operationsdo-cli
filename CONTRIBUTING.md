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
