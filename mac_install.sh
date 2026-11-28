#!/usr/bin/env bash
# Install the operationsdo CLI globally on macOS/Linux with pipx, from this checkout.
#
# pipx, not uv or Poetry: the rest of this fleet is Poetry-based, and Poetry has no
# equivalent of a global tool install (it manages per-project virtualenvs). pipx puts
# `operationsdo` on PATH in its own isolated venv, which is exactly what a CLI wants.
#
#   ./mac_install.sh     install, or upgrade in place after `git pull`
#
# The CLI is not published to PyPI or any package index. Its one non-PyPI dependency, the
# operations.do SDK, is installed by pip from its public GitHub release tag (needs `git`).
set -euo pipefail
cd "$(dirname "$0")"

if ! command -v pipx >/dev/null 2>&1; then
  echo "pipx is not installed. Install it with:  brew install pipx && pipx ensurepath" >&2
  exit 1
fi
if ! command -v git >/dev/null 2>&1; then
  echo "git is not installed — it is needed to fetch the operations.do SDK." >&2
  exit 1
fi

echo "Installing operationsdo CLI from $(pwd) ..."
# --force so a re-run upgrades in place, including over a previous install made by another tool.
pipx install --force "$(pwd)"

echo
echo "Done: $(command -v operationsdo)"
operationsdo --help >/dev/null && echo "Run 'operationsdo --help' to verify."
