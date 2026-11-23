#!/usr/bin/env bash
# Step 0, spike 2: send ONE small JSON request to your own llama-server and measure the speed.
# Uses only curl and python3. Talks only to a loopback address.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: spike_model.sh [URL]

URL  base address of your running llama-server.
     Default: http://127.0.0.1:8080
     Only loopback IP addresses are allowed (127.x.x.x or [::1]).
     The name "localhost" is refused. Use 127.0.0.1.

API key: if your server needs one, put it in the environment variable
QA_LLM_API_KEY. Never give it as an argument. The script never prints it.

The script sends one chat request that asks for JSON with a small schema,
checks the answer, and prints tokens per second.
EOF
}

url="http://127.0.0.1:8080"
if [ "$#" -gt 1 ]; then
  echo "Error: too many arguments." >&2; usage >&2; exit 2
fi
if [ "$#" -eq 1 ]; then
  case "$1" in
    -h|--help) usage; exit 0 ;;
    -*) echo "Error: unknown option." >&2; usage >&2; exit 2 ;;
    *) url="$1" ;;
  esac
fi

for tool in curl python3; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "Error: $tool is not installed." >&2; exit 2
  fi
done

# Rule: the request may only go to this machine. The host must be a loopback IP address.
# A name is refused, because a name can point to another machine.
if ! python3 -I - "$url" <<'EOF'
import ipaddress
import sys
from urllib.parse import urlsplit

try:
    parts = urlsplit(sys.argv[1])
    port = parts.port
    host = parts.hostname or ""
    ok = (
        parts.scheme in ("http", "https")
        and parts.username is None
        and parts.password is None
        and parts.query == ""
        and parts.fragment == ""
        and ipaddress.ip_address(host).is_loopback
    )
except ValueError:
    ok = False
sys.exit(0 if ok else 1)
EOF
then
  echo "Error: the URL is not a loopback address. Use for example http://127.0.0.1:8080" >&2
  exit 2
fi

echo "Before you trust this model, check by hand:"
echo "  - the model file comes from its original publisher"
echo "  - you wrote down its hash (sha256sum FILE)"
echo "  - you read the chat template inside the file"

workdir="$(mktemp -d)"
trap 'rm -rf -- "$workdir"' EXIT

cat >"$workdir/request.json" <<'EOF'
{
  "messages": [
    {"role": "system", "content": "You answer only with JSON."},
    {"role": "user", "content": "Write the word ok into the field answer. Write the number of days in a week into the field number."}
  ],
  "max_tokens": 256,
  "temperature": 0,
  "stream": false,
  "response_format": {
    "type": "json_schema",
    "json_schema": {
      "name": "spike",
      "strict": true,
      "schema": {
        "type": "object",
        "properties": {
          "answer": {"type": "string"},
          "number": {"type": "integer"}
        },
        "required": ["answer", "number"],
        "additionalProperties": false
      }
    }
  }
}
EOF

# The key goes to curl through standard input, not through the command line,
# so other users cannot see it in the process list.
curl_config() {
  if [ -n "${QA_LLM_API_KEY:-}" ]; then
    case "$QA_LLM_API_KEY" in
      *'"'*|*'\'*|*$'\n'*|*$'\r'*)
        echo "Error: QA_LLM_API_KEY has a character that is not allowed." >&2
        return 1
        ;;
    esac
    printf 'header = "Authorization: Bearer %s"\n' "$QA_LLM_API_KEY"
  fi
}

fail() {
  echo "RESULT model JSON answer: no ($1)"
  echo "RESULT model tokens per second: not measured"
  exit 1
}

if ! curl_config >"$workdir/curl.conf"; then
  exit 2
fi

echo "Sending one request to ${url%/}/v1/chat/completions"
# --noproxy '*': never send this request through a proxy from the environment.
curl_rc=0
curl --silent --show-error --noproxy '*' --max-time 600 \
  --config - \
  --header 'Content-Type: application/json' \
  --data-binary "@$workdir/request.json" \
  --output "$workdir/response.json" \
  --write-out '%{http_code} %{time_total}\n' \
  -- "${url%/}/v1/chat/completions" \
  <"$workdir/curl.conf" >"$workdir/meta.txt" 2>"$workdir/curl.err" || curl_rc=$?
rm -f -- "$workdir/curl.conf"

if [ "$curl_rc" -ne 0 ]; then
  fail "curl could not reach the server, curl exit code $curl_rc"
fi
read -r http_code time_total <"$workdir/meta.txt"
if [ "$http_code" != "200" ]; then
  fail "the server answered with HTTP status $http_code"
fi

# The server answer is untrusted data. Python only parses it and prints fixed text and numbers.
rc=0
python3 -I - "$workdir/response.json" "$time_total" <<'EOF' || rc=$?
import json
import sys


def fail(reason: str) -> None:
    print(f"RESULT model JSON answer: no ({reason})")
    print("RESULT model tokens per second: not measured")
    sys.exit(1)


def number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


try:
    with open(sys.argv[1], encoding="utf-8") as handle:
        body = json.load(handle)
except (OSError, ValueError):
    fail("the server answer is not JSON")

try:
    content = body["choices"][0]["message"]["content"]
except (KeyError, IndexError, TypeError):
    fail("the server answer has no choices[0].message.content")

try:
    data = json.loads(content)
except (TypeError, ValueError):
    fail("the model text is not JSON")

if not isinstance(data, dict) or set(data) != {"answer", "number"}:
    fail("the model JSON does not have exactly the fields answer and number")
if not isinstance(data["answer"], str):
    fail("the field answer is not a string")
if isinstance(data["number"], bool) or not isinstance(data["number"], int):
    fail("the field number is not an integer")

print("RESULT model JSON answer: yes (the answer parses and matches the schema)")

timings = body.get("timings") if isinstance(body, dict) else None
usage = body.get("usage") if isinstance(body, dict) else None
speed = number(timings.get("predicted_per_second")) if isinstance(timings, dict) else None
tokens = number(usage.get("completion_tokens")) if isinstance(usage, dict) else None
wall = float(sys.argv[2])

if speed is not None and speed > 0:
    count = number(timings.get("predicted_n"))
    extra = f", {count:.0f} tokens" if count is not None else ""
    print(f"RESULT model tokens per second: {speed:.1f} (from the server's timing fields{extra})")
elif tokens is not None and tokens > 0 and wall > 0:
    print(
        f"RESULT model tokens per second: {tokens / wall:.1f} "
        f"(from wall-clock time, {tokens:.0f} tokens in {wall:.1f} s; this includes prompt time)"
    )
else:
    print("RESULT model tokens per second: not measured (no timing fields and no usage numbers)")
EOF
echo "Note: this was one short request. The speed with a full context is lower. Measure that too."
exit "$rc"
