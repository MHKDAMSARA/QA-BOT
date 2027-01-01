#!/usr/bin/env bash
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
kit="${XDG_CACHE_HOME:-$HOME/.cache}/qa-bot-real-phone"

python=""
for candidate in python3.14 python3.13 python3.12 python3; do
  if command -v "$candidate" >/dev/null 2>&1 \
     && "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
    python="$(command -v "$candidate")"
    break
  fi
done
if [ -z "$python" ]; then
  echo "Python 3.12 or newer is needed (python3)." >&2
  exit 2
fi
echo "Python: $python"

missing=()
if [ ! -x "$kit/tools/bin/uv" ] && ! "$python" -c 'import ensurepip' 2>/dev/null; then
  missing+=("Python cannot make a virtual environment. On Ubuntu or Debian: sudo apt install python3-venv")
fi
if [ "$(uname -s)" = "Linux" ]; then
  if [ ! -e /dev/kvm ]; then
    missing+=("There is no /dev/kvm, so the emulator has no hypervisor. A server or a virtual machine without nested virtualization cannot run the phone (WSL 2 on Windows 11 has /dev/kvm).")
  elif [ ! -r /dev/kvm ] || [ ! -w /dev/kvm ]; then
    if grep -qi microsoft /proc/version 2>/dev/null; then
      again="then in Windows: wsl --shutdown, and open WSL again"
    else
      again="then log out and in again"
    fi
    missing+=("/dev/kvm is there, but $(id -un) may not use it: sudo usermod -aG kvm $(id -un), $again")
  fi
fi
if [ "${#missing[@]}" -gt 0 ]; then
  echo "This computer cannot run the real-phone checks yet:" >&2
  for line in "${missing[@]}"; do
    echo "  - $line" >&2
  done
  exit 2
fi

if [ ! -x "$kit/tools/bin/uv" ]; then
  echo "Setting up the tools of the kit in $kit/tools (once)..."
  rm -rf "$kit/tools"
  "$python" -m venv "$kit/tools"
  "$kit/tools/bin/python" -m pip install --disable-pip-version-check --quiet uv
fi

unset VIRTUAL_ENV
export UV_PROJECT_ENVIRONMENT="$kit/env"
export UV_LINK_MODE=copy
exec "$kit/tools/bin/uv" run --project "$repo" --frozen --python "$python" python "$here/realcheck.py" "$@"
