#!/usr/bin/env bash
# Step 0, point 6: is /dev/kvm there and can this user use it?
# This script only reads. It changes nothing.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: check_kvm.sh

Checks if /dev/kvm exists and if this user can open it.
Prints one RESULT line. Changes nothing. Needs no root.
EOF
}

if [ "$#" -gt 0 ]; then
  case "$1" in
    -h|--help) usage; exit 0 ;;
    *) echo "Error: this script takes no arguments." >&2; usage >&2; exit 2 ;;
  esac
fi

answer="no"
reason=""
if [ ! -e /dev/kvm ]; then
  reason="/dev/kvm does not exist"
elif [ ! -c /dev/kvm ]; then
  reason="/dev/kvm is not a device file"
elif [ ! -r /dev/kvm ] || [ ! -w /dev/kvm ]; then
  reason="/dev/kvm exists, but this user cannot open it (often: the user is not in the group 'kvm')"
else
  answer="yes"
  reason="/dev/kvm exists and this user can read and write it"
fi

echo "User: $(id -un)"
if [ "$answer" = "yes" ]; then
  echo "A microVM is possible on this machine."
  echo "Note: this script did not start a virtual machine. It only checked the device file."
else
  echo "Without KVM there is no microVM. These stay OFF in the tool:"
  echo "  - active scans"
  echo "  - code fuzzing (the option \"Fuzzing, small\")"
  echo "  - the Android emulator"
fi
echo "The API tests of Phase 3 do not need KVM."
echo "RESULT KVM: $answer ($reason)"
