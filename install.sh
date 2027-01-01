#!/usr/bin/env bash
# Install the pinned Quark preview into a user-owned Python environment.
set -euo pipefail

fail() {
  printf 'Quark: %s\n' "$*" >&2
  exit 1
}

main() {
  local version=0.13.4
  local checksum=72445dfa4e5c9b60abf1edd4af21405186c224d152db9c13bcb61c7e8229acd0
  local filename="quark_workstation-${version}-py3-none-any.whl"
  local url="https://github.com/nashit8421/quark/releases/download/v${version}/${filename}"
  local data_dir="${XDG_DATA_HOME:-$HOME/.local/share}/quark"
  local bin_dir="$HOME/.local/bin"
  local launcher="$bin_dir/quark"
  local python="${QUARK_PYTHON:-python3}"
  local work previous

  case "$(uname -s)" in
    Darwin|Linux) ;;
    *) fail 'macOS or Linux is required.' ;;
  esac
  command -v curl >/dev/null || fail 'curl is required.'
  command -v "$python" >/dev/null || fail 'Install Python 3.11 or later, then rerun.'
  "$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))' ||
    fail 'Python 3.11 or later is required; set QUARK_PYTHON to its executable if needed.'

  if [[ -e "$launcher" || -L "$launcher" ]]; then
    [[ -L "$launcher" ]] || fail "$launcher already exists and is managed outside this installer."
    previous="$(readlink "$launcher")"
    case "$previous" in
      "$data_dir"/installs/*/bin/quark) ;;
      *) fail "$launcher already points to an installation managed elsewhere." ;;
    esac
    if [[ -x "$launcher" ]] && "${previous%/quark}/python" -c \
      'from importlib.metadata import version; import sys; sys.exit(version("quark-workstation") != sys.argv[1])' \
      "$version" 2>/dev/null; then
      printf 'Quark %s is already installed at %s.\n' "$version" "$launcher"
      return
    fi
  fi

  mkdir -p "$bin_dir" "$data_dir/installs"
  # A venv embeds absolute paths; build it in its final location and publish
  # the launcher only after the wheel and CLI have been checked.
  work="$(mktemp -d "$data_dir/installs/$version.XXXXXXXX")"
  (
    trap 'rm -rf -- "$work"' EXIT
    curl -fsSL --proto '=https' --proto-redir '=https' --retry 2 --connect-timeout 10 \
      --max-time 120 "$url" -o "$work/$filename"
    "$python" - "$work/$filename" "$checksum" <<'PY'
from hashlib import sha256
from pathlib import Path
import sys

if sha256(Path(sys.argv[1]).read_bytes()).hexdigest() != sys.argv[2]:
    raise SystemExit("Quark: the wheel checksum did not match.")
PY
    "$python" -m venv "$work" || fail 'Python could not create a virtual environment. On Debian or Ubuntu, install python3-venv.'
    "$work/bin/python" -m pip --isolated --disable-pip-version-check install \
      --no-index --no-deps "$work/$filename"
    rm -- "$work/$filename"
    "$work/bin/quark" --help >/dev/null
    "$python" - "$work/bin/quark" "$launcher" "${previous:-}" <<'PY'
import os
from pathlib import Path
import sys
import tempfile

target, name, previous = sys.argv[1:]
launcher = Path(name)
if previous:
    with tempfile.TemporaryDirectory(dir=launcher.parent) as directory:
        staged = Path(directory) / "quark"
        staged.symlink_to(target)
        if not launcher.is_symlink() or os.readlink(launcher) != previous:
            raise SystemExit("Quark: the launcher changed during installation.")
        staged.replace(launcher)
else:
    launcher.symlink_to(target)
PY
    trap - EXIT
  )

  printf 'Installed Quark %s. Run: %s --help\n' "$version" "$launcher"
  case ":$PATH:" in
    *":$bin_dir:"*) ;;
    *) printf 'To run quark by name, add %s to PATH.\n' "$bin_dir" ;;
  esac
}

main "$@"
