#!/usr/bin/env bash
# Step 0, spike 1: can a rootless container run with no network? Does gVisor work?
# The script starts small containers and removes them again. It installs nothing.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: spike_sandbox.sh [--pull] IMAGE

Answers three questions with rootless podman:
  1. Can a container run with no network, read-only root, no capabilities
     and no-new-privileges?
  2. Does the same work with gVisor (--runtime runsc)?
  3. Inside the no-network container, is there really no route out?

IMAGE   a small image you already have. It must contain "true" and "cat"
        (for example an Alpine or Debian image).
--pull  let podman download the image if it is missing. This uses the network.
        Without this flag the script never uses the network.

The script refuses to run as root. The proxy test is not in this script.
EOF
}

pull="no"
image=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --pull) pull="yes" ;;
    -*) echo "Error: unknown option." >&2; usage >&2; exit 2 ;;
    *)
      if [ -n "$image" ]; then
        echo "Error: give one image name only." >&2; usage >&2; exit 2
      fi
      image="$1"
      ;;
  esac
  shift
done

if [ -z "$image" ]; then
  echo "Error: the image name is missing." >&2; usage >&2; exit 2
fi

# Rule: the spike is about ROOTLESS containers. As root the answer means nothing.
if [ "$(id -u)" -eq 0 ]; then
  echo "Error: do not run this script as root. Run it as the tool user." >&2
  exit 2
fi

r_basic="not checked"; why_basic=""
r_gvisor="not checked"; why_gvisor=""
r_route="not checked"; why_route=""

print_results() {
  echo "RESULT container with no network: $r_basic ($why_basic)"
  echo "RESULT gVisor: $r_gvisor ($why_gvisor)"
  echo "RESULT no route out: $r_route ($why_route)"
}

stop_early() {
  why_basic="$1"; why_gvisor="$1"; why_route="$1"
  print_results
  exit 0
}

workdir="$(mktemp -d)"
trap 'rm -rf -- "$workdir"' EXIT

# The same locked-down flags for every container in this spike.
# "--pull never" makes sure podman does not use the network here.
run_locked() {
  podman run --rm --pull never --network none --read-only \
    --cap-drop all --security-opt no-new-privileges "$@"
}

if ! command -v podman >/dev/null 2>&1; then
  stop_early "podman is not installed"
fi

if ! podman image exists "$image" 2>/dev/null; then
  if [ "$pull" = "yes" ]; then
    echo "Image is missing. Downloading it (network is used now)."
    if ! podman pull -- "$image" >"$workdir/pull.log" 2>&1; then
      stop_early "podman could not download the image"
    fi
  else
    stop_early "the image is not on this machine; get it first or use --pull"
  fi
fi

# Question 1
echo "Step 1: container with no network, read-only, no capabilities."
if run_locked -- "$image" true >"$workdir/basic.log" 2>&1; then
  r_basic="yes"; why_basic="the container ran and ended with exit code 0"
else
  r_basic="no"; why_basic="podman run failed; last line: $(tail -n 1 "$workdir/basic.log" | tr -d '\r' | cut -c1-200)"
fi

# Question 2
echo "Step 2: the same with gVisor."
runsc_path="$(command -v runsc || true)"
if [ -z "$runsc_path" ]; then
  why_gvisor="runsc is not installed or not in PATH"
elif run_locked --runtime "$runsc_path" -- "$image" true >"$workdir/gvisor.log" 2>&1; then
  r_gvisor="yes"; why_gvisor="the container ran with runsc and ended with exit code 0"
else
  r_gvisor="no"; why_gvisor="podman run with runsc failed; last line: $(tail -n 1 "$workdir/gvisor.log" | tr -d '\r' | cut -c1-200)"
fi

# Question 3: read the kernel's own tables inside the container.
# No route out means: the IPv4 route table is empty and "lo" is the only interface.
echo "Step 3: look for a route out, inside the no-network container."
if [ "$r_basic" != "yes" ]; then
  why_route="step 1 did not work"
elif ! run_locked -- "$image" cat /proc/net/route >"$workdir/route.txt" 2>"$workdir/route.err" \
  || ! run_locked -- "$image" cat /proc/net/dev >"$workdir/dev.txt" 2>>"$workdir/route.err"; then
  why_route="could not read /proc/net inside the container (the image needs 'cat')"
else
  routes="$(tail -n +2 "$workdir/route.txt" | grep -c . || true)"
  others="$(tail -n +3 "$workdir/dev.txt" | cut -d: -f1 | tr -d ' ' | grep -v -x -e lo -e '' | tr '\n' ' ' || true)"
  if [ "$routes" -eq 0 ] && [ -z "$others" ]; then
    r_route="yes"; why_route="no IPv4 route and only the interface lo (checked with the normal runtime, not gVisor)"
  else
    r_route="no"; why_route="found $routes route(s); other interfaces: ${others:-none}"
  fi
fi

print_results
echo "Not checked here: the allow-list proxy. That spike is not in the kit yet."
