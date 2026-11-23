#!/usr/bin/env bash
# Step 0, point 7: the zero-code baseline.
# Runs the project's own tests and the scanners that are installed.
# It writes only into a new output folder outside the project.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: baseline.sh [--out DIR] [--rules DIR] [--osv-online] PROJECT [-- TEST COMMAND...]

PROJECT       the project folder to check.
TEST COMMAND  the project's own test command, after "--". It runs inside PROJECT.
              Example: baseline.sh ~/pilot -- python -m pytest -q

--out DIR     new folder for the output. It must not exist and must be outside PROJECT.
              Default: ${XDG_STATE_HOME:-$HOME/.local/state}/qa-baseline/<date_time>
--rules DIR   folder or file with local rules for opengrep / semgrep.
              Without it the code scanner does not run (no rules are downloaded).
--osv-online  let osv-scanner ask the online OSV database. This sends the names and
              versions of your packages to the internet. Without this flag
              osv-scanner uses only a local database that you downloaded before.

Scanners used if installed: opengrep or semgrep, osv-scanner, betterleaks or gitleaks.
The script prints one line per step: ran / not installed / failed.
It never prints scanner output. Read it in the output folder.
Exit code: 0 when all steps were tried, 2 for a wrong call.
EOF
}

die() {
  echo "Error: $1" >&2
  exit 2
}

out=""
rules=""
osv_online="no"
project=""
test_cmd=()

while [ "$#" -gt 0 ]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --out) [ "$#" -ge 2 ] || die "--out needs a folder."; out="$2"; shift ;;
    --rules) [ "$#" -ge 2 ] || die "--rules needs a folder or file."; rules="$2"; shift ;;
    --osv-online) osv_online="yes" ;;
    --) shift; test_cmd=("$@"); break ;;
    -*) die "unknown option. Use --help." ;;
    *) [ -z "$project" ] || die "give one project folder only."; project="$1" ;;
  esac
  shift
done

[ -n "$project" ] || { usage >&2; die "the project folder is missing."; }
[ -d "$project" ] || die "the project folder does not exist."
project="$(realpath -- "$project")"

if [ -n "$rules" ]; then
  [ -e "$rules" ] || die "the rules path does not exist."
  rules="$(realpath -- "$rules")"
fi

# Rule: the output is private (it can hold secrets) and must not land inside the project.
umask 077
if [ -z "$out" ]; then
  out="${XDG_STATE_HOME:-$HOME/.local/state}/qa-baseline/$(date +%Y-%m-%d_%H%M%S)"
fi
[ ! -e "$out" ] || die "the output folder exists already. Give a new one."
out="$(realpath -m -- "$out")"
case "$out/" in
  "$project"/*) die "the output folder must be outside the project." ;;
esac
mkdir -p -- "$(dirname -- "$out")"
mkdir -- "$out"
chmod 700 -- "$out"

# Warning about isolation. The script cannot make itself safe. It can only say what it sees.
if [ -e /run/.containerenv ] || [ -e /.dockerenv ]; then
  echo "Note: this seems to run inside a container."
else
  echo "WARNING: this run is NOT isolated. The tests and scanners run as the user"
  echo "         '$(id -un)' with all rights of this user (files, keys, network)."
  echo "         Step 0 says: run it as the separate tool user, inside the container."
fi
if [ -w "$project" ]; then
  echo "WARNING: this user can write to the project folder. The tool user should have read-only access."
fi

echo "Output folder: $out"

# report NAME EXIT_CODE FINDINGS_CODE FILES
# FINDINGS_CODE: the exit code that this tool uses for "found something" ("" if none).
report() {
  local name="$1" rc="$2" findings_rc="$3" files="$4"
  if [ "$rc" -eq 0 ]; then
    echo "STEP $name: ran (exit code 0). Output: $files"
  elif [ -n "$findings_rc" ] && [ "$rc" -eq "$findings_rc" ]; then
    echo "STEP $name: ran (exit code $rc: findings, or an error; read the log). Output: $files"
  else
    echo "STEP $name: failed (exit code $rc). Output: $files"
  fi
}

first_installed() {
  local tool
  for tool in "$@"; do
    if command -v "$tool" >/dev/null 2>&1; then
      echo "$tool"
      return 0
    fi
  done
  return 0
}

run_tests() {
  if [ "${#test_cmd[@]}" -eq 0 ]; then
    echo "STEP tests: not run (no test command given after \"--\")."
    return 0
  fi
  local rc=0
  (cd -- "$project" && "${test_cmd[@]}") >"$out/tests.log" 2>&1 </dev/null || rc=$?
  report "tests" "$rc" "" "$out/tests.log"
}

run_code_scanner() {
  local tool rc=0
  tool="$(first_installed opengrep semgrep)"
  if [ -z "$tool" ]; then
    echo "STEP code scanner (opengrep or semgrep): not installed."
    return 0
  fi
  if [ -z "$rules" ]; then
    echo "STEP code scanner ($tool): not run (no local rules; give --rules DIR)."
    return 0
  fi
  local args=(scan --config "$rules" --sarif --output "$out/code-scan.sarif")
  if [ "$tool" = "semgrep" ]; then
    # Semgrep: no usage metrics, no version check.
    args+=(--metrics=off --disable-version-check)
  fi
  "$tool" "${args[@]}" -- "$project" >"$out/code-scan.log" 2>&1 </dev/null || rc=$?
  report "code scanner ($tool)" "$rc" "" "$out/code-scan.sarif and $out/code-scan.log"
}

run_osv() {
  local rc=0
  if ! command -v osv-scanner >/dev/null 2>&1; then
    echo "STEP dependency scanner (osv-scanner): not installed."
    return 0
  fi
  local args=(scan -r --format json --output-file "$out/osv.json")
  if [ "$osv_online" = "no" ]; then
    args+=(--offline-vulnerabilities)
  fi
  osv-scanner "${args[@]}" "$project" >"$out/osv.log" 2>&1 </dev/null || rc=$?
  report "dependency scanner (osv-scanner)" "$rc" "1" "$out/osv.json and $out/osv.log"
  if [ "$rc" -ne 0 ] && [ "$osv_online" = "no" ]; then
    echo "     Offline mode needs a local database. See the README."
  fi
}

run_secret_scanner() {
  local tool rc=0
  tool="$(first_installed betterleaks gitleaks)"
  if [ -z "$tool" ]; then
    echo "STEP secret scanner (betterleaks or gitleaks): not installed."
    return 0
  fi
  # --redact: the scanner hides the secret values in what it prints.
  # Its output goes to files only. This script never shows it.
  "$tool" dir --no-banner --redact --report-format json \
    --report-path "$out/secrets.json" "$project" >"$out/secrets.log" 2>&1 </dev/null || rc=$?
  report "secret scanner ($tool)" "$rc" "1" "$out/secrets.json and $out/secrets.log"
}

run_tests
run_code_scanner
run_osv
run_secret_scanner

echo "RESULT baseline: all steps were tried. Read the files in $out"
echo "Keep this folder private. It can hold secrets from the project."
