#!/usr/bin/env bash
# Install (or upgrade) the operationsdo CLI with pipx — macOS and Linux (Manjaro/Arch, Debian/Ubuntu, Fedora).
#
#   curl -fsSL https://raw.githubusercontent.com/pamfilico/operationsdo-cli/main/install.sh | bash
#   curl -fsSL https://raw.githubusercontent.com/pamfilico/operationsdo-cli/main/install.sh | bash -s -- --version v0.46.0
#   ./install.sh --local        from a checkout of this repo (developing the CLI)
#   ./install.sh --no-prerequisites   never install python3/pipx/git; only say what is missing
#
# Needs python3 (3.10+), git and pipx. When one is missing it installs them with this OS's package manager
# (pacman, apt-get, dnf through sudo, which asks for your password; brew on macOS), then puts pipx's bin
# directory on PATH (pipx ensurepath). After installing it runs `operationsdo doctor`, which lists what else
# this machine needs (Docker, Claude Code, ...) and how to get it. Later upgrades: `operationsdo update`.
set -euo pipefail

REPOSITORY_URL="https://github.com/pamfilico/operationsdo-cli.git"
REQUESTED_VERSION="main"   # GitHub main is always the latest release
INSTALL_FROM_CHECKOUT=0
INSTALL_PREREQUISITES=1

while [ $# -gt 0 ]; do
  case "$1" in
    --version) REQUESTED_VERSION="${2:?--version needs a tag, e.g. v0.46.0}"; shift 2 ;;
    --version=*) REQUESTED_VERSION="${1#--version=}"; shift ;;
    --local) INSTALL_FROM_CHECKOUT=1; shift ;;
    --no-prerequisites) INSTALL_PREREQUISITES=0; shift ;;
    -h|--help) sed -n '2,14p' "${BASH_SOURCE[0]:-/dev/null}" 2>/dev/null || true; exit 0 ;;
    *) echo "unknown option: $1 (use --version vX.Y.Z, --local or --no-prerequisites)" >&2; exit 2 ;;
  esac
done
case "$REQUESTED_VERSION" in main|v*) ;; *) REQUESTED_VERSION="v$REQUESTED_VERSION" ;; esac

# ── which OS family: decides the install hints ─────────────────────────────────────────────────────
os_family() {
  if [ "$(uname -s)" = "Darwin" ]; then echo macos; return; fi
  local identifiers=""
  if [ -r /etc/os-release ]; then
    # shellcheck disable=SC1091
    identifiers="$(. /etc/os-release; echo "${ID:-} ${ID_LIKE:-}")"
  fi
  case " $identifiers " in
    *" arch "*|*" manjaro "*|*" endeavouros "*) echo arch ;;
    *" debian "*|*" ubuntu "*) echo debian ;;
    *" fedora "*|*" rhel "*|*" centos "*) echo fedora ;;
    *) echo linux ;;
  esac
}
FAMILY="$(os_family)"

install_hint() {   # the one command that installs python3, pipx and git on this OS
  case "$FAMILY" in
    macos)  echo "brew install python pipx git" ;;
    arch)   echo "sudo pacman -S --needed python python-pipx git" ;;
    debian) echo "sudo apt-get install python3 pipx git" ;;
    fedora) echo "sudo dnf install python3 pipx git" ;;
    *)      echo "install python3 (3.10+), pipx and git with your package manager" ;;
  esac
}

python_is_new_enough() {
  command -v python3 >/dev/null 2>&1 \
    && python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null
}

prerequisites_present() {
  python_is_new_enough && command -v git >/dev/null 2>&1 && command -v pipx >/dev/null 2>&1
}

stop_with_hint() {
  echo "$1" >&2
  echo "Install the prerequisites with:" >&2
  echo "  $(install_hint)" >&2
  echo "then run this installer again." >&2
  exit 1
}

# Runs the package manager, as root through sudo when needed. sudo asks for the password on the terminal,
# which works under `curl | bash` too; the package manager runs non-interactively (--noconfirm / -y) so it
# never reads this script's own stdin as answers.
install_prerequisites() {
  local as_root=""
  if [ "$FAMILY" != macos ] && [ "$(id -u)" != 0 ]; then
    command -v sudo >/dev/null 2>&1 || stop_with_hint "python3 (3.10+), git or pipx is missing, and there is no sudo to install them."
    as_root="sudo"
  fi
  case "$FAMILY" in
    macos)
      command -v brew >/dev/null 2>&1 || stop_with_hint "python3 (3.10+), git or pipx is missing, and Homebrew is not installed (https://brew.sh)."
      set -x; brew install python pipx git; { set +x; } 2>/dev/null ;;
    arch)
      set -x; $as_root pacman -S --needed --noconfirm python python-pipx git </dev/null; { set +x; } 2>/dev/null ;;
    debian)
      set -x; $as_root apt-get update -qq </dev/null; $as_root apt-get install -y python3 pipx git </dev/null; { set +x; } 2>/dev/null ;;
    fedora)
      set -x; $as_root dnf install -y python3 pipx git </dev/null; { set +x; } 2>/dev/null ;;
    *)
      stop_with_hint "python3 (3.10+), git or pipx is missing, and this installer does not know your package manager." ;;
  esac
}

# ── prerequisites: python3 (3.10+), git, pipx ──────────────────────────────────────────────────────
if ! prerequisites_present; then
  if [ "$INSTALL_PREREQUISITES" = 0 ]; then
    stop_with_hint "operationsdo needs python3 (3.10+), git and pipx (--no-prerequisites: not installing them)."
  fi
  echo "Installing the prerequisites (python3, pipx, git) for $FAMILY; sudo may ask for your password:"
  install_prerequisites || stop_with_hint "The package manager failed.$( [ "$FAMILY" = arch ] && printf ' On Manjaro/Arch a stale package database is the usual cause: run sudo pacman -Syu first.')"
  hash -r
  python_is_new_enough || stop_with_hint "Python 3.10 or newer is needed (found $(python3 -V 2>&1 || echo none))."
  prerequisites_present || stop_with_hint "python3, git or pipx is still missing after installing."
fi

# ── install ───────────────────────────────────────────────────────────────────────────────────────
if [ "$INSTALL_FROM_CHECKOUT" = 1 ]; then
  SOURCE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  [ -f "$SOURCE/pyproject.toml" ] || { echo "--local: $SOURCE is not a checkout of operationsdo-cli" >&2; exit 2; }
else
  SOURCE="git+$REPOSITORY_URL@$REQUESTED_VERSION"
fi
echo "Installing operationsdo from $SOURCE ($FAMILY) ..."
# --force: a re-run upgrades in place, also over an install made by another tool.
pipx install --force "$SOURCE"

BIN_DIRECTORY="$(pipx environment --value PIPX_BIN_DIR 2>/dev/null || true)"
BIN_DIRECTORY="${BIN_DIRECTORY:-$HOME/.local/bin}"
echo
OPEN_NEW_TERMINAL=0
case ":$PATH:" in
  *":$BIN_DIRECTORY:"*) ;;
  *)
    # Adds the pipx bin directory to the shell's startup file (bash, zsh, fish); takes effect in a new terminal.
    echo "Adding $BIN_DIRECTORY to your PATH (pipx ensurepath) ..."
    pipx ensurepath >/dev/null 2>&1 || echo "pipx ensurepath failed; add $BIN_DIRECTORY to PATH yourself." >&2
    OPEN_NEW_TERMINAL=1
    export PATH="$BIN_DIRECTORY:$PATH"   # for the rest of this script (doctor below)
    echo ;;
esac

# ── what else does this machine need ───────────────────────────────────────────────────────────────
# (a release older than 0.46.0, installed with --version, has no doctor)
if "$BIN_DIRECTORY/operationsdo" doctor --help >/dev/null 2>&1; then
  "$BIN_DIRECTORY/operationsdo" doctor || true
fi
echo
if [ "$OPEN_NEW_TERMINAL" = 1 ]; then
  echo "Installed. Open a new terminal (PATH was updated), then: operationsdo --help"
else
  echo "Installed. Next: operationsdo --help"
fi
echo "Upgrade later with: operationsdo update"
