# Step 0 kit

Small scripts for Step 0 of `PLAN.md`. You run them yourself, on your own Linux machine.
They need no root. They install nothing. They delete nothing of yours.
Each script prints `RESULT` lines. Copy these lines into your notes.

## Important: what was NOT tested

The author of this kit could not run the real tools. The build machine had no podman,
no gVisor, no `llama-server`, no scanners and no `/dev/kvm`.

Tested there:

- `bash -n` on every script, `--help`, and wrong arguments.
- `check_kvm.sh`: only the "no" path.
- `spike_sandbox.sh`: only the refusal as root and the argument errors.
  **No podman command in it was ever run.**
- `spike_model.sh`: against a small fake server, not a real `llama-server`.
- `baseline.sh`: with a trivial test command and with fake scanner programs that only
  printed their arguments. **No real scanner was ever run.**

Not confirmed (read the tool's own `--help` if a step fails):

- **podman / gVisor:** all flags are written from memory. Rootless gVisor may need extra
  setup on your machine (for example a runtime entry in `containers.conf`).
- **llama-server:** the request shape (`response_format` with `type: json_schema`), the
  `timings` object with `predicted_per_second`, and the `/v1/chat/completions` path were
  read in `tools/server/README.md`. That README shows the header
  `Authorization: Bearer <key>` only as an example. Not confirmed: that `timings` is in
  every chat answer of your build. If it is missing, the script uses wall-clock time.
- **osv-scanner:** `scan -r`, `--format json`, `--output-file` and
  `--offline-vulnerabilities` were read in its docs. The docs say nothing about telemetry
  or update checks, so no flag is set for that. Where the local database must be stored
  was not checked: read the "offline mode" page of osv-scanner.
- **gitleaks:** `dir`, `--no-banner`, `--redact`, `--report-format`, `--report-path` were
  read in its README. The README says `--redact` hides secrets "from logs and stdout".
  It does not say that the report file is redacted too. So treat `secrets.json` as secret.
  The README names no telemetry and no update check.
- **betterleaks:** its docs were not read. The script gives it the same arguments as
  gitleaks. This is a guess.
- **semgrep:** `--metrics=off`, `--disable-version-check`, `--config`, `--sarif`,
  `--output` are written from memory, not checked today.
- **opengrep:** its docs were not read. It gets `scan --config --sarif --output` only.
  No telemetry flag is set, because none could be confirmed.
- **The proxy spike is not in the kit yet.** The question "can a second container reach
  one allowed host through a small proxy, and no other host?" has no script. Test it by
  hand, or write "not checked".

## The order (from PLAN.md, Step 0)

1. Answer the questions in section 12 of `PLAN.md`. (No script.)
2. Pick one pilot project that has tests and bug-fix history. (No script.)
3. Create a separate OS user for the tool, with read-only access to the repository.
   No push rights, no SSH keys, no cloud keys. (No script. Run the next steps as this user.)
4. Spike 1, sandbox: `spike_sandbox.sh`
5. Spike 2, model: `spike_model.sh`
6. KVM: `check_kvm.sh`
7. Zero-code baseline: `baseline.sh`. Run it for a few days and read the output.

## The scripts

### 4. `spike_sandbox.sh` - container with no network, gVisor

```
./spike_sandbox.sh IMAGE
```

`IMAGE` is a small image that is already on the machine and has `true` and `cat`.
The script does not download it. Add `--pull` if podman may download it (uses the network).
It refuses to run as root. It answers:

- container with no network, read-only root, no capabilities, no-new-privileges: yes / no / not checked
- the same with gVisor (`--runtime runsc`): yes / no / not checked
- no route out inside that container: yes / no / not checked. It reads `/proc/net/route`
  and `/proc/net/dev` in the container. It checks IPv4 routes and the interface list,
  with the normal runtime only.

### 5. `spike_model.sh` - one JSON request to your model

First, by hand: take the model from its original publisher, write down its hash
(`sha256sum FILE`), read the chat template in the file. Then start one pinned
`llama-server` build yourself, on a loopback address. Then:

```
./spike_model.sh                         # uses http://127.0.0.1:8080
./spike_model.sh http://127.0.0.1:9000
```

If the server needs a key, set it in the environment variable `QA_LLM_API_KEY` before the call.
Do not put it on the command line. The script never prints it.

The script refuses every URL that is not a loopback IP address (also the name `localhost`).
It sends one small request and prints if the JSON answer is valid, and tokens per second.
This is one short request. The plan asks for the speed at the real context size:
measure that too, by hand.

### 6. `check_kvm.sh` - KVM

```
./check_kvm.sh
```

It only looks at the file `/dev/kvm`. It does not start a virtual machine.

### 7. `baseline.sh` - your tests and three scanners

```
./baseline.sh ~/pilot -- python -m pytest -q
./baseline.sh --rules ~/rules ~/pilot -- python -m pytest -q
```

- Everything after `--` is your project's own test command. It runs inside the project folder.
- Scanners run only if they are installed: `opengrep` or `semgrep`, `osv-scanner`,
  `betterleaks` or `gitleaks`. Take them from their official release pages and check the
  published checksum. The script does not do that.
- The code scanner needs local rules (`--rules DIR`). Without them it does not run,
  because the script never downloads rules.
- `osv-scanner` runs in offline mode. It needs a local database that you downloaded
  before. With `--osv-online` it asks the online database: this sends the names and
  versions of your packages to the internet.
- Output: a new folder with mode 700, outside the project. Default:
  `~/.local/state/qa-baseline/<date_time>`. Change it with `--out DIR`.
- The script prints one line per step: ran / not installed / failed. It never prints
  test or scanner output. Keep the output folder private: it can hold secrets.
- The script itself is **not a sandbox**. It prints a warning when it does not run in a
  container. If spike 1 said yes, run it as the tool user inside the container.

## Write your answers here

- Container with no network: yes / no
- No route out: yes / no
- Proxy with an allow-list: yes / no / not checked (no script yet)
- gVisor: yes / no (if no: every report will say "sandbox: basic", and Phase 5 stays OFF)
- KVM: yes / no
- Model: ____ tokens per second (short request), ____ at the real context size
- Profile (PLAN.md section 5): ____
- Baseline: ran on these days: ____ . Did you read the output? yes / no
