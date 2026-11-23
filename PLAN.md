# Local QA Tool: idea review and build plan

Date: 2026-11-23. Status: plan only. No code is written yet.

This plan is written in simple English on purpose.

---

## 1. Short answer

**The idea is good. Build it. But change three things first.**

1. **"Fully automatic" is not possible today.** The tool can do most of the work alone. But no tool can decide alone if a behaviour is *correct*. You will still check a short list every day.
2. **"Everything at once" is too big for one person.** All targets × all test types is about five projects. The plan puts them in order. The most useful part comes first. There are two stop points where the tool is already complete.
3. **"Any spec" cannot mean the same quality on every machine.** About half of the tool needs no LLM and no GPU. It runs on a normal computer with about 4 cores / 8 GB RAM (estimate, not measured). The LLM half needs one strong machine (the "brain"). Your phone, tablet and weak laptop are screens for that brain.

If you accept these three changes, this is a strong project, and it fits a security researcher very well: your code and your vulnerability findings stay on your own machines (unless you choose to run the tool on a VPS, see section 5).

**Honest size** (estimates, see section 8): the first complete tool (stop point A) takes about 7 to 10 full-time weeks, or 5 to 8 months at 12 hours a week. The whole wish list takes more than one year full-time. My advice: commit only to stop point A.

**Your three questions:** good or bad → sections 1 and 3. Suggestions → sections 3, 4 and 9. How to build → section 7.

---

## 2. What you asked for

| Topic | Your answer |
|---|---|
| Meaning of "QA" | Both: automatic software testing **and** a chat to ask questions about your systems |
| What to test | Web apps, APIs / backend, source code, mobile and desktop apps |
| Test types | Functional, security (your own systems only), unit-test writing, performance |
| Hardware | Any spec. Must work on low-spec machines. Use it from phone, tablet, laptop, desktop and sometimes a VPS |
| Engine | Local LLM with RAG, fully automatic |

### Words used in this plan

| Word | Meaning |
|---|---|
| RAG | Before the model answers, code searches your files and gives the model the right pieces |
| Oracle | The thing that knows the *expected* result of a test |
| Gate | An automatic check after a step. If the output fails, it is thrown away |
| Mutant | A small bug put into your code on purpose, to check if your tests catch it |
| Kill a mutant | A test fails because of the mutant. This is good: the test caught the bug |
| Mutation test | Make many mutants and count how many your tests kill |
| Flaky test | A test that sometimes passes and sometimes fails with no code change |
| Fingerprint | A stable ID for a finding, so the same finding is not reported twice |
| SARIF | A standard file format for scanner results |
| API contract | A file (OpenAPI) that lists every endpoint with its inputs and outputs |
| Repo map | A list of the files, classes and functions in your code |
| Recipe | A fixed, named way to answer one type of question. Code runs it, not the model |
| Pinned | Fixed to one exact version |
| Profile | A hardware level. It decides which features are ON |
| gVisor | An extra protection layer between a container and the host system |
| KVM | The Linux feature that runs virtual machines at full speed |
| MicroVM | A very small virtual machine. A stronger sandbox than a container. Needs Linux with KVM |
| Spike | A short test, one or two days, to see if something works on your machine |
| Go / no-go | A written decision: continue with a feature, or switch it off |

---

## 3. Honest review of the idea

### What is good

- **Privacy.** A local model keeps source code and security findings on your own hardware.
- **Half of the tool needs no LLM.** Test runs, coverage, mutation tests, scanners, API tests and reports work with no model and no GPU. You get value before any model is installed.
- **Good tools that cost nothing already exist** for almost every part. Most of your work is glue code, not new engines.
- **You are the right user.** You can judge security findings yourself. That is the one skill the tool cannot replace.
- **RAG fits the job.** A small local model has a small memory. RAG gives it the right code, written requirements and test history for each small step.

### What is risky or wrong

- **The oracle problem.** A test must know the *expected* result. If the LLM reads only your code, it writes tests that say "the code does what the code does". Bugs included. Expected behaviour must come from you: an approved API contract, a list of rules, or examples you confirm once.
- **Small local models are weak at long tasks.** One step is fine. Ten steps in a row fail often, because errors add up. An AI agent that chooses its own steps ("does QA alone") is not reliable on a local model.
- **Most raw LLM output is thrown away.** In the published Meta work on LLM test writing, only about 1 in 4 generated tests passed all gates (number from the paper, not re-checked today). Unchecked LLM "bug reports" are mostly false. Without strict gates the tool will flood you with noise.
- **No one has measured today's local models on this job.** We found no published result for a current local model writing tests on consumer hardware. Every LLM test-writing feature in this plan is an experiment with a go / no-go decision.
- **The tool is an attack surface.** It runs generated code, reads untrusted text, and holds your code and findings. It needs a sandbox and strict network rules. That is real work with no visible feature.
- **Hard limits.** iOS testing needs a Mac. Android emulators need KVM (most cheap VPS do not have it). A phone cannot run the tool.
- **Maintenance never ends.** About 20 external tools must be kept up to date. Expect a few hours every week, forever (my estimate).

### What is not possible (and the nearest thing that is)

| You want | Reality | Nearest workable thing |
|---|---|---|
| 100% automatic QA | Not possible. Judging "correct" needs a human | Automatic run + automatic gates + a short daily review list |
| Run the tool on a phone | Not possible. No sandbox, no scanners, model too weak | Phone is a screen: read reports, chat, approve |
| Same quality on any spec | Not possible. Test writing needs a GPU | The no-LLM half works without a GPU. LLM jobs wait for the brain |
| The LLM finds bugs alone | Mostly false alarms | Proven scanners find. The LLM explains |
| iOS tests without a Mac | Not possible | Android first. iOS only if you get a Mac |
| Native Windows / macOS / Linux desktop GUI tests | Three separate projects | Electron apps through the web path (Tauri needs extra work). Command-line programs through output tests |
| Performance tests for mobile and desktop apps | Not researched, not in the plan | Performance for APIs, web pages and code only |

---

## 4. The right shape

Do not build "an AI QA engineer". Build this:

> **A local QA pipeline.** Proven tools do the real checking. The local LLM does small, narrow jobs. RAG gives the LLM the right context. You review a short list.

### Seven rules

1. **Code controls the steps, not the model.** The pipeline is a fixed list of stages in normal code. The LLM fills small steps only.
2. **Every LLM step is followed by a gate.** Compiler, test runner, mutation test, scanner, or replay. If the gate fails, the output is thrown away.
3. **The LLM writes labels and drafts. It never decides.** It cannot delete a finding, add a test to your code, skip a test, or make a test weaker. It also cannot change what you see: code sets the order of the review list (proof level first, then scanner severity, then newest code). An LLM rank is only a hint on the card.
4. **"Bug" means reproduced.** Every claim has a proof level: *idea → reported by a tool → reproduced → confirmed by you*. Only reproduced items may notify you.
5. **Expected behaviour comes from you, once.** An approved API contract, a list of rules you mark as correct, confirmed examples.
6. **Only your own systems, enforced by the network.** A scope file lists the allowed targets. A proxy enforces it. A prompt does not.
7. **Measure every LLM feature before you trust it.** A small private test set from your own code tells you if a model or a change is better or worse. It starts in Phase 2 and grows in Phase 5.

### How the pipeline works

```
collect                store             LLM steps            gates                 you
(tests, coverage,  ->  (one SQLite   ->  (label, explain, ->  (build, repeat   ->  review list
 scanners, API          file)             draft)               runs, kill a         (accept /
 tests)                                                        mutant, replay)       reject)
                                                                                       |
                                                                                       v
                                                                                    report
```

### The parts

```
 Phone / tablet / laptop (browser only)
        |
        |  private network (WireGuard or Tailscale) + login
        v
+----------------------- BRAIN NODE (your strongest machine) -----------------------+
|  Web hub: Chat, Review, Runs, Status    qa command line                           |
|  Pipeline (fixed stages in code)  -->   Job queue + store (one SQLite file)       |
|  LLM gateway --> llama-server (local only)     Index: repo map + keyword search   |
|  Sandbox (no network): tests, scanners, generated code                            |
|  Test environment: a throw-away copy of your app with fake data                   |
+-----------------------------------------------------------------------------------+
```

| Part | What it does | Built with |
|---|---|---|
| `qa` command and pipeline | Runs the stages, in order, resumable | Python 3.12+, uv (locked versions), Typer, Pydantic |
| Store | Runs, results, coverage, findings, jobs, your decisions, audit log | One SQLite file |
| Language adapter | Runs your tests, coverage and mutation tests | pytest / Vitest or Jest / JUnit / cargo test, with a mutation tool for that language |
| Scanners | Find security problems in code, dependencies, secrets | Opengrep or Semgrep CE, osv-scanner, Betterleaks or gitleaks |
| Index (the "R" in RAG) | Finds the right code, requirements and history for each LLM step | tree-sitter repo map + SQLite keyword search (BM25) + ripgrep + SQL |
| LLM gateway | One door to the local model: fixed context size, token count, cache, full log | llama.cpp `llama-server`, `openai` Python client, prompt files in git |
| Doctor | Detects your hardware, picks a profile, says what is ON and OFF and why | psutil, GPU query, a one-minute speed test |
| Chat | Answers fixed question types with sources | Recipes: named SQL queries, git diff, search |
| Review list | Accept / reject / later, with a daily limit | SQLite + terminal first, web page later |
| Sandbox | Runs tests, scanners and generated code | Rootless Podman, with gVisor where it runs. No network, read-only root, all capabilities dropped, no-new-privileges, CPU and memory limits, no container socket inside |
| Web hub | Chat, Review, Runs, Status on any device | FastAPI + HTMX, passkey login |
| Reports | What is new, what is proven, what was not tested | Markdown, one HTML file, JUnit XML, SARIF |

The tool itself is written in Python, also when your project uses another language. If you do not write Python, the time estimates grow.

### About RAG

RAG is the helper, not the engine. What goes into the index: your code, your tests, your written requirements and API contract, and past findings and test results (these stay in SQL tables). Start simple and add a layer only when you can measure that it helps:

1. **First:** a repo map (functions and classes from tree-sitter) + keyword search + SQL tables for test history. No embeddings and no vector database yet.
2. **Later, only if keyword search misses things:** an embedding model and a vector index.
3. **Last, only if measured:** a reranker.

Do **not** use RAG to decide what is correct, to check API contracts, or to measure coverage. Deterministic tools do that better.

---

## 5. Devices and hardware

### One brain, many screens

| Device | Role |
|---|---|
| Your strongest machine | **Brain**: model, store, sandbox, web hub |
| Laptop without a good GPU | Browser client. Or it runs the no-LLM half itself and uses the brain's model over the private network |
| Phone, tablet | **Screen only**: read reports, chat, review, approve. Get a push message when the night run ends |
| VPS | Good use: it hosts the test copy of your app with fake data. It can also run the no-LLM half, but then your source code and the scan results are on another company's computer. Do this only for code you accept to put there. A CPU-only VPS is too slow to be the brain |

Never open the web hub or the model server to the public internet. Use a private network plus a login.

If you use Tailscale: keep the client updated, never switch on Funnel, and leave Tailscale SSH off. The research found reports of root-level bugs in Tailscale SSH and Serve from October 2026 (secondary sources only; the vendor page was not reachable). Plain WireGuard has no third party.

### Hardware profiles

The `qa doctor` command picks the profile. A job that needs a stronger profile **waits** and says why. A weaker profile never answers in its place.

| Profile | Machine | What is ON | What is OFF |
|---|---|---|---|
| **none** | A computer with about 4 cores / 8 GB RAM (estimate) | Test runs, coverage, mutation tests, scanners, API tests, search, reports, review list, chat recipes called by name | All LLM steps (they wait) |
| **cpu-small** | CPU only, 16 GB RAM recommended | All of the above + slow night jobs: classify failures, short summaries | Test writing, LLM ranking of security findings, live chat |
| **gpu-8-12** | 8 to 12 GB VRAM | Live chat, explanations, advisory labels. Test writing only as an experiment | LLM ranking of security findings, more than 3 repair tries |
| **gpu-16** | 16 GB VRAM | Decided by measurement on your card | Decided by measurement |
| **gpu-24** | 24 GB VRAM | All features may be switched ON. Test writing is still an experiment (Phase 5) | Nothing is OFF because of hardware |
| **gpu-48+** | 48 GB+ or a large-memory Mac | Same features as gpu-24. Not measured | No new feature. The review list stays |
| **remote** | Weak device + reachable brain | Same as the brain's profile, over the private network | Any model address outside your private network |

ON means: allowed on this hardware. **Nothing in this table is measured. Do not buy hardware because of it.** Build Phase 1 and Phase 2 on the machine you have, then decide.

### Model candidates

The Qwen names and release dates were confirmed in the official Qwen README on GitHub. Gemma 4 E4B is named in Google's Gemma README. **I could not open the model pages, so licence, file size and speed are not verified.** Check the model page and run `qa doctor` on your own machine before you trust any of them.

| Profile | Candidates to test |
|---|---|
| cpu-small | Qwen3.5-4B or Gemma 4 E4B |
| gpu-8-12 | Qwen3.5-9B |
| gpu-24 | Qwen3.6-27B or Qwen3.8-27B |

All in 4-bit form (the usual compressed size). Run one main model at a time until you have measured that two fit on your card.

Runtime: **llama.cpp `llama-server`**. It gives an OpenAI-style API and can force valid JSON output. Ollama is fine for a first try.

Set the context size by hand in both runtimes. Ollama's default is about 4,000 tokens on cards under 24 GB. `llama-server` has a `--fit` option, on by default, that can shrink the context to make a model fit. In both cases a long prompt is cut without a clear error.

---

## 6. What is automatic and what needs you

| Fully automatic | Needs you |
|---|---|
| Run tests, coverage, scanners on every push and every night | Approve the API contract and the examples (once per project) |
| Find what is new since the last run | Accept or reject each generated test |
| Test your API against the approved contract | Confirm that a reported bug is a real bug |
| Reproduce a failure 3 times before reporting it | Approve every active security scan and every load test |
| Write test drafts and check them with gates | Change the scope file |
| Explain and group findings | Update tools and models |
| Answer fixed chat questions with sources | Decide go / no-go for each experiment |
| Build the report and send a push message | About 10 minutes of review per day (my estimate) |

---

## 7. Build plan

**Rules for the whole plan**

- One pilot project. One programming language for the code under test. More projects in the same language: after stop point B. A second language is a new adapter (test runner, coverage, mutation tool, container image). It is not estimated. Add it only when you have a real need.
- Do not start a phase until you have used the previous one for a week.
- The main branch always runs. One command installs the tool again. Keep a short "how to run" note. You will pause for weeks sometimes.
- The tool has its own tests, most of all for the gates and the scope guard. A broken gate gives no error. It just lets bad results through.
- All messages from the tool use short, fixed sentences in simple English.
- Effort numbers are **full-time weeks for one person and they are estimates, not measurements**. Part-time takes much longer (see section 8).

### Step 0: Decide and test the ground (3 to 5 days)

Do it in this order:

1. Answer the questions in section 12.
2. Pick **one pilot project** that already has some tests and some bug-fix history. If it has none, write 5 tests by hand first.
3. Create a separate OS user for the tool, with **read-only** access to the repository. No push rights, no SSH keys, no cloud keys.
4. **Spike 1, sandbox:** can a rootless container run your tests with no network on your machine? Does gVisor work there? (Not tested for WSL2 or macOS.) Can a second container reach one allowed host through a small proxy, and no other host?
5. **Spike 2, model:** take one small model from its original publisher, note its hash, and read the chat template inside the file. Start one pinned `llama-server` build with it. Send one JSON request. Measure the speed at the real context size.
6. Check if `/dev/kvm` exists on the brain (one minute). Without it there is no microVM. Then active scans, code fuzzing (the option "Fuzzing, small") and an Android emulator stay OFF in this tool. The API tests of Phase 3 do not need KVM.
7. **Zero-code baseline (half a day):** a small script that runs your existing tests and three scanners on the pilot project. Run it as the tool user, inside the container if spike 1 says yes. Take the scanners from their official release pages and check the published checksum. Switch off telemetry and update checks, and use offline mode where it exists. Run it for a few days. If you do not read this output, a bigger tool will not help.

*Done when:* the answers are written down, and you wrote one line for each spike:

1. Container with no network: yes or no. Proxy with an allow-list: yes or no. gVisor: yes or no. If gVisor works, use it from Phase 1 for tests and scanners too. If not, Phases 1 to 4 use a plain rootless container, every report says "sandbox: basic" (a plain container shares the kernel with the host; it is not a strong wall), and Phase 5 stays OFF.
2. Model: tokens per second, and your profile from section 5. No GPU is not a fail. Phase 1 needs no model.

If the container spike fails (the usual reason is a Windows or macOS host): run the tool inside a Linux virtual machine, or on a spare Linux machine, and repeat the spike. Time limit: 2 days. This path is not researched. If it fails too, keep the baseline script and stop here.

### Phase 1: Daily run, no LLM (3 to 4 weeks)

Goal: one command that tests and scans the pilot project and shows only what is new. Works with no model and no GPU.

Aim for a first `qa run` with a report after 1 to 2 weeks. The fetch step, version pinning and the phone page fill the rest.

- `qa doctor` (first version: it checks that the tools and the container work), `qa run`, `qa report`.
- **How a run starts:** a git hook only writes a note "run commit X" into a queue folder. The tool's own service, running as the tool user, picks it up. The hook never runs `qa` itself, because a hook runs as you, with your keys. A timer starts one run every night.
- The tool works on its own clean copy of the commit (tracked files only), never on your working folder. So a local `.env` file with real passwords never enters the sandbox, the index or a prompt.
- One SQLite file for everything. An append-only audit log.
- One language adapter: tests → results + coverage.
- Three scanners → one common format (SARIF) → fingerprint → "new" or "known".
- **Secrets:** when the tool saves a result of the secret scanner, it keeps only the file, the line and the rule name. It never keeps the secret. Every line that the secret scanner flagged is masked in every text before it is stored.
- **Sandbox:** tests and scanners run in a container with **no network**, read-only root, source mounted read-only, all capabilities dropped, no-new-privileges, limits for CPU, memory, processes and time.
- **Two self-checks before every run:** the sandbox cannot reach the internet, and cannot read a fake secret on the host. A failed check stops the run.
- **Fetch step:** it runs in its own container and downloads dependencies, scanner rules and the vulnerability database. It sees only the lock files, not your source code and not the store. It only downloads; install scripts are off where the package manager allows it. Building happens later, in the no-network container. Its only network is a small allow-list proxy with a short written host list: the package registries, the rule source, the vulnerability database. If the proxy spike failed, every report says "fetch step: network not limited".
- Every finding has a proof level. Every number in the report comes from the database, never from a model.
- The report has a **"not tested, and why"** section.
- Every job stores what it needs to run: the hardware profile, and special things such as a GPU, KVM or a connected Android phone. This costs one day now and saves a redesign later.
- All tools are pinned by version and hash.
- A rule for how long to keep old files, and a backup of the SQLite file. It holds your review decisions and your private test set. Test once that you can restore it.
- **Phone, read-only (2 to 4 days):** the report page inside a private network, behind a login. All text is shown as plain text. A push message (ntfy, with an access token) says only "run finished, N items".

*Done when:* `qa run` works with no model installed. Both self-checks pass. A second run on the same commit shows zero new items. A request to the report page without login gets nothing. You used it on 5 working days and the report was worth opening.

### Phase 2: Explain and ask (3 to 5 weeks)

Goal: the local LLM explains results, and you can ask questions.

Low-spec paths:

- **If your profile is `none`:** build only the index, the recipes as plain commands and the review list. Skip the gateway, the labels and the test sets until you have a brain. Your stop point A is then: daily run + plain recipes + report on your phone.
- **If your profile is `cpu-small`:** labels and the test-set run happen at night, and you call recipes by name.

What you build:

- **Model server:** `llama-server` runs as its own OS user. It can read the model folder only, not the repository and not the store. It listens on the local address only and has no outgoing network. Model files come from the original publisher, with a pinned hash and a chat template you have read.
- **LLM gateway:** API key, fixed context size, token count before every call (fail loudly if too long), cache, full log of every prompt and answer. Mask secret-scanner hits before the call and before the log. Let the model think in free text first, then force JSON only for the final answer. Check every JSON schema once at start-up.
- **`qa doctor`, second version:** hardware profile, speed test, a list of what is ON and OFF with reasons.
- **LLM labels:** classify a test failure (product bug, test bug, environment, flaky), explain a finding in simple words, suggest duplicates. Labels never hide or delete anything.
- **Index v0:** repo map + keyword search + SQL. Re-index only changed files. Refuse to run on an old index. Skip third-party code copied into your repository, and files made by tools.
- **Chat v1 in the terminal (`qa ask`):** about 9 fixed question types:
  why did test X fail · what changed since the last green run (all tests passed) · which tests are flaky · where are coverage gaps · open findings by severity · summary of a run · slowest tests · explain this code · what was not tested.
  Two more come later: "which endpoints have no tests" after Phase 3 (it needs the API contract), and "tests that touch a function" only if your coverage tool can record coverage per test.
  The model picks the question type. Code fetches the evidence. The model writes a short answer that points to the evidence. Code checks every source and **refuses when there is no evidence**. With no model, the same recipes work as plain commands.
- **Review list v1 in the terminal:** accept, reject with a reason, later. Code sets the order and the daily limit. Items over the limit are counted on the page, never dropped.
- **Private test sets v0:** 20 to 30 labelling cases, 30 to 50 chat questions (some must be refused), a few prompt-injection traps. A scorecard is printed after every run.

*Done when:* before you measure, you wrote down your pass mark: the lowest score you accept (for example: the right recipe in 8 of 10 questions). The number is your own choice, not a research result. Then you measured on your own test set how often chat picks the right recipe and gives valid sources. If the scorecard reaches your pass mark, chat is ON. If it does not after two rounds of prompt changes, chat stays as plain commands and you go on. Labels never change the order or the number of items in the review list. You used `qa ask` for a week.

> ### STOP POINT A: this is a complete tool
> Daily run + explanations + chat + report on your phone. Use it every day for 3 to 4 weeks before you build more.
> **Stop rule:** if you open the report fewer than 3 days a week, stop building and find out why.

### Phase 3: API tests on a safe target (3 to 5 weeks)

Goal: find real API bugs with no LLM needed.

- **Scope file (`scope.yaml`):** allowed hosts, ports, URL prefixes, environment name, load limits, a production deny list. The file belongs to your own account. The tool user can only read it. You change it in a terminal on the brain.
- **Scope proxy:** the sandbox has no network except one proxy, and the proxy allows only the hosts in the scope file. This proxy is a second, separate one. The test container is never connected to the fetch proxy from Phase 1.
- **Network map, written down, for every part:** the sandbox may reach only the test environment, through the scope proxy. The test environment may reach only its own fakes: no route to the internet, to your real database or to the store. The model server and the store accept connections from the pipeline only.
- **Throw-away test environment:** a copy of your app with fake data. Outside services (payment, e-mail, SMS) are replaced by fakes. Reset between runs. It has its own config file with test values and never reads your real `.env`. This is work on your *project*, not on the tool, and every new project needs it again. The 3 to 5 weeks of this phase assume that your app already starts with one command (for example a compose file) and has fake data. If not, add 1 to 3 weeks. They are not in section 8.
- **Expected-behaviour files (30 to 60 minutes per project, stored in git):**
  1. an API contract generated from your framework or from recorded traffic, then **corrected and approved by you**. Record traffic only in the test environment and delete the recording after the contract is made;
  2. a list of rules that you mark as correct ("never returns another user's data", "total is never negative");
  3. 5 to 10 confirmed examples per feature (input → expected output).
- **Schemathesis** tests the API against the approved contract. It also runs checks that need no expected result from you: crash, server error, wrong response shape, timeout, slow response.
- **Reproduce by replay:** the exact failing request is sent 3 times in a clean environment. Only then is it "reproduced".
- Optional LLM help: realistic input values, login steps, explanation of a failure.

*Done when:* tests prove all of this:

1. A request to a host outside the scope file is blocked.
2. A name lookup (DNS) from the sandbox for an outside name gets no answer. IPv6 is blocked too.
3. The proxy checks the resolved address: a scope name that points to an address outside the scope is refused, and a redirect to another host is blocked.
4. A request from inside the app container to an outside host fails.
5. For a target that is not on the brain itself (for example the test copy on a VPS), each run starts only after the tool has read a proof-of-ownership file on that target.
6. A bug that you put in on purpose (for example: one endpoint returns a server error) is found, replayed 3 times, and appears in the report with its evidence.

### Phase 4: Web hub for all your devices (3 to 4 weeks)

Goal: chat and review from phone, tablet, laptop.

- One small web app with four tabs: **Chat, Review, Runs, Status**. It can be added to the phone home screen.
- Passkey login. Passkeys need HTTPS and a host name: Tailscale gives both; with plain WireGuard you need your own local name and certificate.
- Private network only. No public port.
- The hub can show the scope file but cannot change it. Active scans and load tests add their own fresh confirmation when you build those options.
- **Hardening:** scanner output, server responses and model text are always shown as plain text. Check the Host and Origin header on every request. A CSRF token on every action. A strict Content-Security-Policy. Never serve a raw HTML report from another tool on the hub's address.
- **Remote model setting** for weak machines: the weak machine talks to the gateway on the brain, with a login token, never to `llama-server` itself. It accepts only the local address or the brain's address inside your private network. Any other address is refused. Every answer shows the profile and model used.
- A "stop everything" button. A plan for a lost phone (remove the device).

*Done when:* a request without login gets nothing, even inside the private network. A port scan from outside finds nothing. You finish a daily review on your phone.

### Phase 5: Unit-test writing, as an experiment (6 to 8 weeks)

**First, with no LLM, on any profile:**

- **The mutation step.** Your language needs a maintained mutation tool. Checked on primary pages: Python (mutmut, cosmic-ray) and JavaScript / TypeScript (StrykerJS). Reported by one researcher but not re-checked: Java (PIT) and Rust (cargo-mutants). Not checked at all: Kotlin, Go, C#, PHP, C / C++, Swift. Run the tool on changed files only, at night, with a time limit. Store the mutants that your old tests miss. This list is already a useful "weak tests" report. (Run time on a weak machine is not measured.)
- **The test set from section 10:** 10 to 20 real bug-fix commits and some clean cases. Without it the go / no-go has no numbers.

With no GPU, or with no mutation tool for your language, stop here. Without the mutation step there is no safe gate for generated tests.

**Then the test-writing loop, only if both are true:**

- you have a machine with about 8 to 12 GB VRAM or more;
- gVisor or a stronger sandbox runs on your machine. Generated code never runs in a weaker one.

What you build:

- The loop, for one function at a time:
  **pick target → fetch context → LLM writes one test file → build → run 5 times in random order → the test must kill a mutant that your old tests do not kill → review list.**
- A test that only raises coverage is not enough. It must kill a mutant.
- At most 2 to 3 repair tries. The gates are outside the model's control.
- Any package the model wants that is not already in your lock file is blocked.
- Two labels: **hardening** tests (pass on current code) and **catching** tests (come from your confirmed examples and fail on current code). Catching tests go to the review list as possible bugs, not as tests to add.
- **What "accept" does:** the tool writes the accepted test as a patch file in an output folder. You apply and commit it yourself. The tool never writes to your repository.
- The self-checks from Phase 1 and Phase 3 run before every night run.
- **Go / no-go:** before the first night run, write down your own minimum: how many accepted tests per week are worth your review time. Run the loop for 10 nights, then decide once. Expect a small number: most drafts fail the gates, and the gates themselves are slow. On a small model it may be only a few tests per night. The rest of the tool keeps working. A "no-go" is an acceptable result.
- **Time limit:** if the loop does not run from start to end after 8 full-time weeks (about 6 months at 12 hours a week), write "no-go" and stop.

*Done when:* the scorecard shows accepted tests per night, mutants killed and flaky rate, and your decision is written down.

> ### STOP POINT B: the core product is done
> Everything below is a menu. Pick by your real needs, one item at a time, each after a month of using the one before.

### Options menu

| Option | What you get | Effort (estimate) |
|---|---|---|
| **Performance, small** | k6 load script from your API contract at a low fixed rate against the test environment. A/B micro-benchmarks on the same machine. Lighthouse for 3 to 5 pages. The LLM only explains results. No model runs during a measurement. Numbers from different machines or different sandbox setups are never compared | 3 to 4 weeks |
| **Web UI tests** | The LLM writes plain Playwright tests **once**, from a text view of the page (no vision model). After that they run with no model. A broken test gives a proposed fix for you to review. **This is an experiment, like Phase 5:** no one has measured a local model on this job. Test it on 5 to 10 flows of your own app first, then decide go / no-go. If no-go, you write the tests by hand and the tool only runs them. While the LLM drives the browser, the browser runs in the microVM (see the spike under "Active security scans"). With no microVM, the LLM step is OFF. Electron apps use the same path (Playwright's Electron support is still marked experimental). Tauri apps need a second driver; that is extra work and not in this estimate | 4 to 5 weeks |
| **Active security scans** | First a 2-day spike: does a microVM run on your brain? (First candidate: Firecracker. It needs Linux with KVM.) If not, this option and the option "Fuzzing, small" stay OFF, and you run ZAP and nuclei by hand. Then: ZAP and nuclei (pinned, cloud features off) against the test environment only, in the microVM, with your approval for every run and the proof-of-ownership check from Phase 3. "Confirmed" only after reproduction | 3 to 5 weeks |
| **Fuzzing, small** | Standard fuzzers for your language (libFuzzer, Atheris, Jazzer, cargo-fuzz, Go fuzz; their status was not checked). The LLM drafts the harness. A crash is always wrong, so no expected result is needed. Runs in the microVM | Not estimated |
| **Android** | Maestro flows on one real phone over USB. The LLM writes the flow from a text view of the screen. **Also an experiment:** test it on 5 to 10 flows first, then decide go / no-go. Static security scan of your app (mobsfscan, MobSF). The app build must point at the test environment, because a real phone is outside the scope proxy | 4 to 6 weeks |
| **Command-line programs** | Approved-output tests and speed checks (hyperfine) | Small, inside the language adapter |

### Probably never, for one person

Add one of these only when you can measure a real need: extra runner machines, automatic wake-up of the GPU machine, embeddings and reranker (only if measured, see "About RAG"), an MCP server, vision-model agents, iOS without a Mac, native desktop GUI automation.

### Where each wish lands

| You asked for | Where | Honest note |
|---|---|---|
| Local LLM with RAG | Phase 2 (gateway + index) | The search part is a repo map + keyword search + SQL. No embeddings and no vector database at the start |
| Fully automatic | Section 6 | The tool runs alone every night. You review a short list. 100% automatic is not possible |
| Chat about my systems | Phase 2 (terminal), Phase 4 (all devices) | Fixed question types with sources. Not open chat about any topic |
| Source code | Phase 1 (run + scan), Phase 5 (write tests) | |
| APIs / backend | Phase 3 | Works with no LLM |
| Web apps | Option: Web UI tests | UI tests come after stop point B. Before that, a web app is covered through its code (Phase 1) and its API (Phase 3) |
| Mobile apps | Option: Android | iOS needs a Mac |
| Desktop apps | Electron through the Web UI option. Command-line programs through output tests | Native GUI is not in the plan. Tauri needs extra work |
| Functional tests | Phases 1, 3, 5 and the UI options | |
| Security tests | Phase 1 (static), option (active) | Scanners find, the LLM explains |
| Unit-test writing | Phase 5 | Experiment with go / no-go |
| Performance | Phase 3 (slow-response check), option (load + benchmarks) | Only "faster or slower than before on the same machine" |
| Any spec | Profiles in section 5 | Quality depends on hardware. The no-LLM half needs about 4 cores / 8 GB RAM |
| Phone, tablet, laptop, desktop, VPS | Phase 1 (read report), Phase 4 (full web hub) | The phone is a screen, not the brain. A VPS is for the test copy of your app, not for your code and findings |

---

## 8. Time, honestly

All numbers are estimates. Nothing here is measured. They can move by 30% or more when your language, OS and hardware are known.

| Goal | Full-time (sum of the phases) | Part-time, about 12 hours a week |
|---|---|---|
| Stop point A (daily run, explanations, chat, report on phone) | 7 to 10 weeks | 5 to 8 months |
| Stop point B (plus API tests, web hub, unit-test experiment) | 19 to 27 weeks | 15 to 21 months |
| The whole wish list (all options, fuzzing not counted) | 33 to 47 weeks | 2 to 3 years |

Two things are **not** in this table:

- **Waiting weeks.** The rules of this plan (one week of use after each phase, 3 to 4 weeks at stop point A, one month between options) add about 6 to 8 calendar weeks before stop point B, and 3 to 5 months for the options. This is the same in both columns.
- **Upkeep during the build.** Updates and review start in Phase 1, not after the build. From stop point A on they take about 2 to 4 of your 12 hours each week. So the part-time numbers after stop point A grow by about a quarter to a half.

Estimates like these are also usually too low. Add 30 to 50% for real life. With all of this, the whole wish list is more than one year full-time, or 3 years and more part-time. In practice that means it will not be finished.

**My advice:** commit only to stop point A. Decide about stop point B after one month of real use. Treat every option as optional.

From stop point A on: about 10 minutes of review per day, and a few hours per week to update tools.

Other costs that are not counted here:

- **Money.** The main cost is a GPU, if you do not have one. Do not buy one because of the table in section 5: model sizes and speeds are not verified. Phase 1 needs no GPU. Decide after you have measured. Other costs: electricity for night runs, and maybe a VPS, an Android test phone, or a Mac for iOS.
- **Each new project.** It needs its own test environment and its own expected-behaviour files. Plan days to weeks, not hours.

---

## 9. Safety rules for the tool itself

1. **Only your own systems.** The scope file is enforced by the network, not by a prompt.
2. **Never production by default.** Active scans, API tests and load tests run only against the throw-away test environment with fake data.
3. **Tests, scanners and generated code run only in the sandbox.** No network, with one exception: a test that must talk to the test environment reaches it through the scope proxy and nothing else. Code written by the LLM needs gVisor or stronger.
4. **The LLM cannot act.** Labels and drafts only.
5. **Secrets are kept out of prompts by design.** Test passwords are put in by code at run time; the model sees only a placeholder. Lines flagged by the secret scanner are masked before they are stored, logged or sent to the model. A pattern scanner misses unusual secrets. So the prompt log and the cache are as sensitive as your code: same disk encryption, same backup rule, never copied to the phone.
6. **Separate OS user, read-only repository access.** The tool never has push rights. It works on its own clean copy of each commit. Your git hook never runs the tool as you.
7. **Local addresses only.** Remote use only through the private network plus login.
8. **Pin everything** by version and hash. Wait a few days before taking a new version, unless it is a security fix. Never auto-install a package that the model suggested.
9. **Model files** only from the original publisher, with a pinned hash. A hash also pins a bad file, so the source matters. Read the chat template inside a model file before first use. `llama-server` runs as its own OS user, reads only the model folder, and has no outgoing network. Update it on a fixed update day, and at once for a security fix.
10. **Cloud features stay off:** nuclei `-ai`, secret verification against online services, Semgrep login, scanner telemetry and update checks, any cloud fallback, device farms.
11. **No "fall back to a weaker sandbox".** These features need a microVM: active scans, code fuzzing, browser sessions driven by the LLM. If your machine has none, the feature is OFF and says why.
12. **Everything is logged** in an append-only audit log.
13. **Protect the data at rest.** Encrypt the disk of the brain node. A backup holds your code and findings too, so protect it the same way.
14. **Everything the model reads is data, not orders.** Code comments, logs, web pages and scanner output can contain text that tries to steer the model. No filter stops this fully. There are two protections. First, the model cannot act (rule 4). Second, the model cannot change what you see: code sets the order of the review list. An injected text can still make an explanation wrong. Do not accept or reject an item only because the model's text says so.

---

## 10. How you know the tool is good

Build a small private test set from your own code and run it after every change of model, prompt or search:

- real bug-fix commits from your history (the tool should catch the bug on the old commit),
- small bugs put in on purpose (mutants),
- clean cases with no bug (to count false alarms),
- chat questions with known answers.

Scorecard per run: bugs found · mutants killed · how many reports were real · false alarms · flaky rate · time per accepted test · your review minutes.

With 20 to 50 cases the numbers are rough. Run each change at least 3 times before you believe a difference.

---

## 11. Main risks

| Risk | What the plan does |
|---|---|
| Scope too big, project never finished | Two stop points. An options menu. A stop rule |
| The local model is too weak on your hardware | Half of the tool needs no model. Go / no-go for each LLM feature |
| False alarms, so you stop reading the report | Proof levels, reproduce first, daily limit. Unproven items go to a separate list that never notifies you |
| Tests that only repeat current behaviour | Mutant-kill gate, expected-behaviour files, two test labels |
| Your machine is not Linux | Step 0 spike before any other work, with a Linux virtual machine as plan B |
| The tool is attacked or damages data | Sandbox, scope proxy, test environment, read-only user, no public ports |
| Tool versions change every week | Pin by hash, update on a fixed day, re-run the scorecard |
| Your pilot project has no tests or history | Fix that first in Step 0 |

---

## 12. Questions to answer in Step 0

1. Which programming language and test framework do you use most? Do you write Python? (The tool itself is in Python.)
2. Which OS is on your main machine? Do you have a GPU? How much VRAM?
3. Which one existing project can be the pilot? Does it have tests, bug-fix history, an HTTP API and a one-command start (for example a compose file)? If it has no HTTP API, Phase 3 does not apply to it: go to Phase 4, or choose another pilot.
4. How many hours per week can you build? How many minutes per day can you review?
5. Is one machine always on (desktop, mini PC, VPS)?
6. Is "nothing leaves my hardware" a hard rule? (It decides if a rented GPU or a VPS is allowed.)
7. What are your mobile and desktop apps built with (Electron, Tauri, native Android, Flutter, React Native, iOS)? Do you have an Android phone for tests? A Mac?
8. Do you have any API contract (OpenAPI) or written requirements today?

---

## 13. How this plan was made, and what is not verified

- Six research passes plus one fact-check, then four gap-research passes, three separate designs and three judges. This plan combines the points the judges agreed on.
- This document was then reviewed four times by independent reviewers: feasibility, facts, security, plain English. Their findings are applied.
- **Checked today on primary pages** (GitHub, PyPI, npm): these tools are maintained: Schemathesis 4.34, Playwright 1.65, Maestro 2.12, mutmut 3.8, StrykerJS 10.1, Opengrep 2.0, Semgrep CE 1.186, osv-scanner, nuclei 3.11, k6 2.4, Firecracker 1.18, and `llama-server` features (JSON-schema output, parallel slots, embeddings). These are the newest versions seen, not the versions to pin: Schemathesis 4.34 is one day old, and Opengrep 2.0 is ten days old with a new engine, so rule 8 in section 9 applies.
- **Not checked:** the fuzzers in the options menu, Podman, PIT and cargo-mutants (seen by one researcher only), the current stable ZAP version.
- **Not verified:** the licence, file size and speed of every model. Numbers from research papers. Phone and VPS speed figures. All effort estimates. Rootless Podman + gVisor on WSL2 or macOS. Which `llama-server` build is safe to pin (security advisories were not reachable). How to switch thinking on and off for the Qwen models in `llama-server`.
- **Open points to measure on your machine:** how many LLM calls fit in one night, whether two models fit on your GPU together, and which mutation tool exists for your language.
- Do not build on these, they are no longer maintained: Qodo Cover (cover-agent), OSS-Fuzz-Gen, WinAppDriver.
