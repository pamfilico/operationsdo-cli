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
