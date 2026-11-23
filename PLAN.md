# Local QA Tool: idea review and build plan

Date: 2026-11-23. Status: plan only. No code is written yet.

This plan is written in simple English on purpose.

---

## 1. Short answer

**The idea is good. Build it. But change three things first.**

1. **"Fully automatic" is not possible today.** The tool can do most of the work alone. But no tool can decide alone if a behaviour is *correct*. You will still check a short list every day.
2. **"Everything at once" is too big for one person.** All targets × all test types is about five projects. The plan puts them in order. The most useful part comes first. There are two stop points where the tool is already complete.
3. **"Any spec" cannot mean the same quality on every machine.** About half of the tool needs no LLM and runs anywhere. The LLM half needs one strong machine (the "brain"). Your phone, tablet and weak laptop are screens for that brain.

If you accept these three changes, this is a strong project, and it fits a security researcher very well: your code and your vulnerability findings never leave your own machines.

---

## 2. What you asked for

| Topic | Your answer |
|---|---|
| Meaning of "QA" | Both: automatic software testing **and** a chat to ask questions about your systems |
| What to test | Web apps, APIs / backend, source code, mobile and desktop apps |
| Test types | Functional, security (your own systems only), unit-test writing, performance |
| Hardware | Any spec. Must work on low-spec machines. Use it from phone, tablet, laptop, desktop and sometimes a VPS |
| Engine | Local LLM with RAG, as automatic as possible |

### Words used in this plan

| Word | Meaning |
|---|---|
| RAG | Before the model answers, code searches your files and gives the model the right pieces |
| Oracle | The thing that knows the *expected* result of a test |
| Mutant | A small bug put into your code on purpose, to check if your tests catch it |
| Mutation test | Make many mutants and count how many your tests catch |
| Flaky test | A test that sometimes passes and sometimes fails with no code change |
| Fingerprint | A stable ID for a finding, so the same finding is not reported twice |
| SARIF | A standard file format for scanner results |
| Repo map | A list of the files, classes and functions in your code |
| Pinned | Fixed to one exact version |
| Profile | A hardware level. It decides which features are ON |
| Spike | A short test, one or two days, to see if something works on your machine |
| Go / no-go | A written decision: continue with a feature, or switch it off |

---

## 3. Honest review of the idea

### What is good

- **Privacy.** A local model keeps source code and security findings on your own hardware.
- **Half of the tool needs no LLM.** Test runs, coverage, mutation testing, scanners, API fuzzing and reports work on any machine. You get value before any model is installed.
- **Good free tools already exist** for almost every part. Most of your work is glue code, not new engines.
- **You are the right user.** You can judge security findings yourself. That is the one skill the tool cannot replace.
- **RAG fits the job.** A small local model has a small memory. RAG gives it the right code, spec and test history for each small step.

### What is risky or wrong

- **The oracle problem.** A test must know the *expected* result. If the LLM reads only your code, it writes tests that say "the code does what the code does". Bugs included. Expected behaviour must come from you: an approved API contract, a list of rules, or examples you confirm once.
- **Small local models are weak at long tasks.** One step is fine. Ten steps in a row fail often, because errors add up. A free AI agent that "does QA alone" is not reliable on a local model.
- **Most raw LLM output is thrown away.** In the published Meta work on LLM test writing, only about 1 in 4 generated tests passed all filters (number from the paper, not re-checked today). Unfiltered LLM "bug reports" are mostly false. Without strict filters the tool will flood you with noise.
- **No one has measured today's local models on this job.** We found no published result for a current local model writing tests on consumer hardware. Unit-test writing is an experiment in this plan, with a go / no-go decision.
- **The tool is an attack surface.** It runs generated code, reads untrusted text, and holds your code and findings. It needs a sandbox and strict network rules. That is real work with no visible feature.
- **Hard limits.** iOS testing needs a Mac. Android emulators need KVM (most cheap VPS do not have it). A phone cannot run the tool.
- **Maintenance never ends.** About 20 external tools must be kept up to date. Expect a few hours every week, forever (my estimate).

### What is not possible (and the nearest thing that is)

| You want | Reality | Nearest workable thing |
|---|---|---|
| 100% automatic QA | Not possible. Judging "correct" needs a human | Automatic run + automatic filters + a short daily review list |
| Run the tool on a phone | Not possible. No sandbox, no scanners, model too weak | Phone is a screen: read reports, chat, approve |
| Same quality on any spec | Not possible. Test writing needs a GPU | No-LLM half works anywhere. LLM jobs wait for the brain |
| The LLM finds bugs alone | Mostly false alarms | Proven scanners find. The LLM explains and ranks |
| iOS tests without a Mac | Not possible | Android first. iOS only if you get a Mac |
| Native Windows / macOS / Linux desktop GUI tests | Three separate projects | Electron and Tauri apps through the web path. Command-line programs through output tests |
| Performance tests for mobile and desktop apps | Not researched, not in the plan | Performance for APIs, web pages and code only |

---

## 4. The right shape

Do not build "an AI QA engineer". Build this:

> **A local QA pipeline.** Proven tools do the real checking. The local LLM does small, narrow jobs. RAG gives the LLM the right context. You review a short list.

### Seven rules

1. **Code controls the steps, not the model.** The pipeline is a fixed list of stages in normal code. The LLM fills small steps only.
2. **Every LLM step is followed by a hard check.** Compiler, test runner, mutation test, scanner, or replay. If the check fails, the output is thrown away.
3. **The LLM writes labels and drafts. It never decides.** It cannot delete a finding, merge a test, skip a test, or make a test weaker.
4. **"Bug" means reproduced.** Every claim has a proof level: *idea → reported by a tool → reproduced → confirmed by you*. Only reproduced items may notify you.
5. **Expected behaviour comes from you, once.** An approved API contract, a ticked list of rules, confirmed examples.
6. **Only your own systems, enforced by the network.** A scope file lists the allowed targets. A firewall enforces it. A prompt does not.
7. **Measure every LLM feature before you trust it.** A small private test set from your own code tells you if a model or a change is better or worse. It starts in Phase 2 and grows in Phase 5.

### How the pipeline works

```
collect                store             LLM steps            gates                 you
(tests, coverage,  ->  (one SQLite   ->  (label, explain, ->  (build, repeat   ->  review list
 scanners, API          file)             rank, draft)         runs, kill a         (accept /
 tests)                                                        mutant, replay)       reject)
                                                                                       |
                                                                                       v
                                                                                    report
```

### The parts

```
 Phone / tablet / laptop (browser only)
        |
        |  private network (Tailscale or WireGuard) + login
        v
+----------------------- BRAIN NODE (your strongest machine) -----------------------+
|  Web hub: Chat, Review, Runs            qa command line                           |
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
| Index (the "R" in RAG) | Finds the right code, spec and history for each LLM step | tree-sitter repo map + SQLite keyword search (BM25) + ripgrep + SQL |
| LLM gateway | One door to the local model: fixed context size, token count, cache, full log | llama.cpp `llama-server`, `openai` Python client, prompt files in git |
| Doctor | Detects your hardware, picks a profile, says what is ON and OFF and why | psutil, GPU query, a one-minute speed test |
| Chat | Answers fixed question types with sources | Recipes: named SQL queries, git diff, search |
| Review list | Accept / reject / later, with a daily limit | SQLite + terminal first, web page later |
| Sandbox | Runs tests, scanners and generated code with no network | Rootless Podman, gVisor where it works |
| Web hub | Chat, Review, Runs on any device | FastAPI + HTMX, passkey login |
| Reports | What is new, what is proven, what was not tested | Markdown, one HTML file, JUnit XML, SARIF |

### About RAG

RAG is the helper, not the engine. What goes into the index: your code, your tests, your specs and API contract, and past findings and test results (these stay in SQL tables). Start simple and add a layer only when you can measure that it helps:

1. **First:** a repo map (functions and classes from tree-sitter) + keyword search + SQL tables for test history.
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
| VPS | Runs no-LLM jobs, or hosts the test copy of your app with fake data. A CPU-only VPS is too slow to be the brain. A VPS is another company's computer: do not keep real findings there |

Never open the web hub or the model server to the public internet. Use a private network plus a login.

### Hardware profiles

The `qa doctor` command picks the profile. A job that needs a stronger profile **waits** and says why. A weaker profile never answers in its place.

| Profile | Machine | What is ON | What is OFF |
|---|---|---|---|
| **none** | Any machine, about 4 cores / 8 GB RAM | Test runs, coverage, mutation tests, scanners, API tests, search, reports, review list, chat recipes called by name | All LLM steps (they wait) |
| **cpu-small** | CPU only, 16 GB RAM recommended | All of the above + slow night jobs: classify failures, short summaries | Test writing, ranking of security findings, live chat |
| **gpu-8-12** | 8 to 12 GB VRAM | Live chat, explanations, advisory labels. Test writing only as an experiment | Trusted security triage, long repair loops |
| **gpu-16** | 16 GB VRAM | Decided by measurement on your card | Decided by measurement |
| **gpu-24** | 24 GB VRAM (best value) | All features | Nothing by feature |
| **gpu-48+** | 48 GB+ or a large-memory Mac | Same features, faster | No new feature. The review list stays |
| **remote** | Weak device + reachable brain | Same as the brain's profile, over the private network | Any model address outside your private network |

### Model candidates

These names come from web searches on 2026-11-23. **I could not open the model pages, so licence, file size and speed are not verified.** Check the model page and run `qa doctor` on your own machine before you trust any of them.

| Profile | Candidates to test |
|---|---|
| cpu-small | Qwen3.5-4B or Gemma 4 E4B (4-bit) |
| gpu-8-12 | Qwen3.5-9B (4-bit) |
| gpu-24 | Qwen3.6-27B or Qwen3.8-27B (4-bit) |

Run one main model at a time until you have measured that two fit on your card.

Runtime: **llama.cpp `llama-server`**. It gives an OpenAI-style API and can force valid JSON output. Ollama is fine for a first try, but set the context size by hand: its small default cuts long prompts without an error.

---

## 6. What is automatic and what needs you

| Fully automatic | Needs you |
|---|---|
| Run tests, coverage, scanners on every commit and every night | Approve the API contract and the examples (once per project) |
| Find what is new since the last run | Accept or reject each generated test |
| Fuzz your API against the approved contract | Confirm that a reported bug is a real bug |
| Reproduce a failure 3 times before reporting it | Approve every active security scan and every load test |
| Write test drafts and filter them with hard gates | Change the scope file |
| Explain, group and rank findings | Update tools and models |
| Answer fixed chat questions with sources | Decide go / no-go for each experiment |
| Build the report and send a push message | About 10 minutes of review per day (my estimate) |

---

## 7. Build plan

**Rules for the whole plan**

- One pilot project. One programming language. Add more only after stop point B.
- Do not start a phase until you have used the previous one for a week.
- The main branch always runs. One command installs the tool again. Keep a short "how to run" note. You will pause for weeks sometimes.
- The tool has its own tests, most of all for the gates and the scope guard. A broken gate gives no error. It just lets bad results through.
- All messages from the tool use short, fixed sentences in simple English.
- Effort numbers are **full-time weeks for one person and they are estimates, not measurements**. Part-time takes much longer (see section 8).

### Step 0: Decide and test the ground (3 to 5 days)

- Answer the questions in section 12.
- Pick **one pilot project** that already has some tests and some bug-fix history. If it has none, write 5 tests by hand first.
- **Zero-code baseline (half a day):** a small script that runs your existing tests and three scanners on the pilot project. Run it for a few days. If you do not read this output, a bigger tool will not help.
- **Spike 1, sandbox:** can a rootless container run your tests with no network on your machine? Does gVisor work there? (Not tested for WSL2 or macOS.)
- **Spike 2, model:** start one pinned `llama-server` build with one small model. Send one JSON request. Measure the speed at the real context size.
- Check if `/dev/kvm` exists on the brain (one minute). Without it there is no microVM. Then active scans, fuzzing and an Android emulator stay OFF in this tool.
- Create a separate OS user for the tool, with **read-only** access to the repository. No push rights, no SSH keys, no cloud keys.

*Done when:* the answers are written down, and you wrote one line for each spike:

1. Container with no network: yes or no. gVisor: yes or no (needed only for Phase 5).
2. Model: tokens per second, and your profile from section 5. No GPU is not a fail. Phase 1 needs no model.

If the container spike fails (the usual reason is a Windows or macOS host): run the tool inside a Linux virtual machine, or on a spare Linux machine, and repeat the spike. Time limit: 2 days. This path is not researched. If it fails too, keep the baseline script and stop here.

### Phase 1: Daily run, no LLM (3 to 4 weeks)

Goal: one command that tests and scans the pilot project and shows only what is new. Works on any machine with no model.

Aim for a first `qa run` with a report after 1 to 2 weeks. The fetch step, version pinning and the phone page fill the rest.

- `qa doctor`, `qa run`, `qa report`. A git hook starts a run on every push. A timer starts one every night.
- One SQLite file for everything. An append-only audit log.
- One language adapter: tests → results + coverage.
- Three scanners → one common format (SARIF) → fingerprint → "new" or "known". Secrets found by the secret scanner are hidden at import (store place and hash, not the secret).
- Tests and scanners run in a container with **no network**. A separate fetch step downloads dependencies, scanner rules and the vulnerability database first. It may reach only a short written list of hosts: the package registries, the rule source and the vulnerability database. In Phase 1 this list is a written rule only. From Phase 3 the same proxy that enforces the scope file enforces this list too.
- A rule for how long to keep old files, and a backup of the SQLite file. It holds your review decisions and your private test set. Test once that you can restore it.
- Every finding has a proof level. Every number in the report comes from the database, never from a model.
- The report has a **"not tested, and why"** section.
- Every job stores what it needs (profile and abilities) from day one. This costs one day now and saves a redesign later.
- All tools are pinned by version and hash.
- **Phone, read-only (2 to 4 days):** the report page inside a private network, behind a login, plus a push message (ntfy) that says only "run finished, N items".

*Done when:* `qa run` works with no model installed. A second run on the same commit shows zero new items. You used it on 5 working days and the report was worth opening.

### Phase 2: Explain and ask (3 to 5 weeks)

Goal: the local LLM explains results, and you can ask questions.

**If your profile is `none`:** build only the index, the recipes as plain commands and the review list. Skip the gateway, the labels and the test sets until you have a brain. Your stop point A is then: daily run + plain recipes + report on your phone.
**If your profile is `cpu-small`:** labels and the test-set run happen at night, and you call recipes by name.

- **LLM gateway:** local address only, API key, fixed context size, token count before every call (fail loudly if too long), cache, full log of every prompt and answer. Let the model think in free text first, then force JSON only for the final answer. Check every JSON schema once at start-up.
- **`qa doctor` v1:** hardware profile, speed test, a list of what is ON and OFF with reasons.
- **LLM labels:** classify a test failure (product bug, test bug, environment, flaky), explain a finding in simple words, suggest duplicates. Labels never hide or delete anything.
- **Index v0:** repo map + keyword search + SQL. Re-index only changed files. Refuse to run on an old index. Skip vendored and generated files.
- **Chat v1 in the terminal (`qa ask`):** about 9 fixed question types:
  why did test X fail · what changed since the last green run · which tests are flaky · where are coverage gaps · open findings by severity · summary of a run · slowest tests · explain this code · what was not tested.
  Two more come later: "which endpoints have no tests" after Phase 3 (it needs the API contract), and "tests that touch a function" only if your coverage tool can record coverage per test.
  The model picks the question type. Code fetches the evidence. The model writes a short answer that points to the evidence. Code checks every source and **refuses when there is no evidence**. With no model, the same recipes work as plain commands.
- **Review list v1 in the terminal:** accept, reject with a reason, later. A daily limit.
- **Private test sets v0:** 20 to 30 labelling cases, 30 to 50 chat questions (some must be refused), a few prompt-injection traps. A scorecard is printed after every run.

*Done when:* you wrote down the level you accept **before** you measured. Then you measured on your own test set how often chat picks the right recipe and gives valid sources. If the scorecard reaches your level, chat is ON. If it does not after two rounds of prompt changes, chat stays as plain commands and you go on. Labels never change the number of findings. You used `qa ask` for a week.

> ### STOP POINT A: this is a complete tool
> Daily run + explanations + chat + report on your phone. Use it every day for 3 to 4 weeks before you build more.
> **Kill rule:** if you open the report fewer than 3 days a week, stop building and find out why.

### Phase 3: API tests on a safe target (3 to 5 weeks)

Goal: find real API bugs with no LLM needed.

- **Scope file (`scope.yaml`):** allowed hosts, ports, URL prefixes, environment name, load limits, a production deny list. Enforced at the network level. This needs a spike. The simplest safe design: the sandbox has no network except one proxy, and the proxy allows only the hosts in the scope file.
- **Network map, written down:** the sandbox may reach only the test environment. It may not reach the model server, the store or the internet.
- **Throw-away test environment:** a copy of your app with fake data. Outside services (payment, e-mail, SMS) are replaced by fakes. Reset between runs. Test-only passwords. This is work on your *project*, not on the tool, and every new project needs it again. The 3 to 5 weeks of this phase assume that your app already starts with one command (for example a compose file) and has fake data. If not, add 1 to 3 weeks. They are not in section 8.
- **Minimum spec (30 to 60 minutes per project, stored in git):**
  1. an API contract (OpenAPI) generated from your framework or from recorded traffic, then **corrected and approved by you**;
  2. a ticked list of rules ("never returns another user's data", "total is never negative");
  3. 5 to 10 confirmed examples per feature (input → expected output).
- **Schemathesis** tests the API against the approved contract. Free checks: crash, server error, wrong response shape, timeout, slow response.
- **Reproduce by replay:** the exact failing request is sent 3 times in a clean environment. Only then is it "reproduced".
- Optional LLM help: realistic input values, login steps, explanation of a failure.

*Done when:* a test proves that a request to a host outside the scope file is blocked by the network. A bug that you put in on purpose (for example: one endpoint returns a server error) is found, replayed 3 times, and appears in the report with its evidence.

### Phase 4: Web hub for all your devices (3 to 4 weeks)

Goal: chat and review from phone, tablet, laptop.

- One small web app with four tabs: **Chat, Review, Runs, Status**. It can be added to the phone home screen.
- Passkey login. A fresh confirmation for dangerous actions. In this phase the only one is a scope change. Active scans and load tests add their own confirmation when you build those options.
- Private network only. No public port.
- Protect the page from hostile text: scanner output, server responses and model text are always shown as plain text.
- **Remote model setting** for weak machines: accepts only local and private addresses. No silent fallback. Every answer shows the profile and model used.
- A "stop everything" button. A plan for a lost phone (remove the device).

*Done when:* a request without login gets nothing, even inside the private network. A port scan from outside finds nothing. You finish a daily review on your phone.

### Phase 5: Unit-test writing, as an experiment (6 to 8 weeks)

**First, with no LLM, on any profile:**

- **The mutation step.** Your language needs a maintained mutation tool (checked: Python, JavaScript / TypeScript, Java and Kotlin on the JVM, Rust). Run it on changed files only, at night, with a time limit. Store the mutants that your old tests miss. This list is already a useful "weak tests" report. (Run time on a weak machine is not measured.)
- **The test set from section 10:** 10 to 20 real bug-fix commits and some clean cases. Without it the go / no-go has no numbers.

With no GPU, or with no mutation tool for your language, stop here. Without the mutation step there is no safe gate for generated tests.

**Then the test-writing loop, only if both are true:**

- you have a machine with about 8 to 12 GB VRAM or more;
- gVisor or a stronger sandbox runs on your machine. Generated code never runs in a weaker one.

What you build:

- The loop, for one function at a time:
  **pick target → fetch context → LLM writes one test file → build → run 5 times in random order → the test must kill a mutant that your old tests do not kill → review list.**
- A *mutant* is a small bug put into your code on purpose. A test that catches it is a useful test. A test that only raises coverage is not enough.
- At most 2 to 3 repair tries. The gates are outside the model's control.
- Any package the model wants that is not already in your lock file is blocked.
- Two labels: **hardening** tests (pass on current code) and **catching** tests (come from your confirmed examples and fail on current code). Catching tests go to the review list as possible bugs, not as tests to add.
- **What "accept" does:** the tool writes the accepted test as a patch file in an output folder. You apply and commit it yourself. The tool never writes to your repository.
- Three self-checks before every run: the sandbox cannot reach the internet, cannot read a fake secret on the host, cannot reach a host outside the scope.
- **Go / no-go:** before the first night run, write down your own minimum: how many accepted tests per week are worth your review time. Run the loop for 10 nights, then decide once. Expect a small number: most drafts fail the gates, and the gates themselves are slow. On a small model it may be only a few tests per night. The rest of the tool keeps working. A "no-go" is an acceptable result.
- **Time limit:** if the loop does not run from start to end after 8 full-time weeks (about 6 months at 12 hours a week), write "no-go" and stop.

*Done when:* the scorecard shows accepted tests per night, mutants killed and flaky rate, and your decision is written down.

> ### STOP POINT B: the core product is done
> Everything below is a menu. Pick by your real needs, one item at a time, each after a month of using the one before.

### Options menu

| Option | What you get | Effort (estimate) |
|---|---|---|
| **Performance, small** | k6 load script from your API contract at a low fixed rate against the test environment. A/B micro-benchmarks on the same machine. Lighthouse for 3 to 5 pages. The LLM only explains results. No model runs during a measurement. Numbers from different machines or different sandbox setups are never compared | 3 to 4 weeks |
| **Web UI tests** | The LLM writes plain Playwright tests **once**, from a text view of the page (no vision model). After that they run with no model. A broken test gives a proposed fix for you to review. Electron and Tauri apps use the same path | 4 to 5 weeks |
| **Active security scans** | First a 2-day spike: does a microVM run on your brain? (First candidate: Firecracker. It needs Linux with KVM.) If not, this option and fuzzing stay OFF, and you run ZAP and nuclei by hand. Then: ZAP and nuclei (pinned, cloud features off) against the test environment only, in a stronger sandbox (microVM), with your approval for every run. For a target that is not on your own machine, the tool first checks a proof-of-ownership file on that target. "Confirmed" only after reproduction | 3 to 5 weeks |
| **Fuzzing, small** | Standard fuzzers for your language (libFuzzer, Atheris, Jazzer, cargo-fuzz, Go fuzz). The LLM drafts the harness. A crash is a free and honest oracle. Runs in the microVM | Not estimated |
| **Android** | Maestro flows on one real phone over USB. The LLM writes the flow from a text view of the screen. Static security scan of your app (mobsfscan, MobSF) | 4 to 6 weeks |
| **Command-line programs** | Approved-output tests and speed checks (hyperfine) | Small, inside the language adapter |

### Probably never, for one person

Add one of these only when you can measure a real need: extra runner machines, automatic wake-up of the GPU machine, embeddings and reranker, a second programming language, an MCP server, vision-model agents, iOS without a Mac, native desktop GUI automation.

### Where each wish lands

| You asked for | Where | Honest note |
|---|---|---|
| Chat about my systems | Phase 2 (terminal), Phase 4 (all devices) | Fixed question types with sources. Not free chat about everything |
| Source code | Phase 1 (run + scan), Phase 5 (write tests) | |
| APIs / backend | Phase 3 | Works with no LLM |
| Web apps | Option: Web UI tests | |
| Mobile apps | Option: Android | iOS needs a Mac |
| Desktop apps | Electron / Tauri through the Web UI option. Command-line programs through output tests | Native GUI is not in the plan |
| Functional tests | Phases 1, 3, 5 and the UI options | |
| Security tests | Phase 1 (static), option (active) | Scanners find, the LLM explains |
| Unit-test writing | Phase 5 | Experiment with go / no-go |
| Performance | Phase 3 (slow-response check), option (load + benchmarks) | Only "faster or slower than before on the same machine" |
| Any spec | Profiles in section 5 | Quality depends on hardware |
| Phone, tablet, laptop, desktop, VPS | Phase 1 (read report), Phase 4 (full web hub) | The phone is a screen, not the brain |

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

- **Money.** The main cost is a GPU with 12 to 24 GB VRAM, if you do not have one. Also electricity for night runs, and maybe a VPS, an Android test phone, or a Mac for iOS.
- **Each new project.** It needs its own test environment and its own minimum spec. Plan days to weeks, not hours.

---

## 9. Safety rules for the tool itself

1. **Only your own systems.** The scope file is enforced by the network, not by a prompt.
2. **Never production by default.** Active scans, API fuzzing and load tests run only against the throw-away test environment with fake data.
3. **Generated code runs only in the sandbox, with no network.**
4. **The LLM cannot act.** Labels and drafts only.
5. **Secrets never go into a prompt.** Found secrets are hidden when they enter the store.
6. **Separate OS user, read-only repository access.** The tool never has push rights.
7. **Local addresses only.** Remote use only through the private network plus login.
8. **Pin everything** by version and hash. Wait a few days before taking a new version, unless it is a security fix. Never auto-install a package that the model suggested.
9. **Model files** only from the original publisher, with a pinned hash. A hash also pins a bad file, so the source matters. Keep `llama-server` updated and run it without special rights.
10. **Cloud features stay off:** nuclei `-ai`, TruffleHog secret verification, Semgrep login, any cloud fallback, device farms.
11. **No "fall back to a weaker sandbox".** If a feature needs a microVM and your machine has none, the feature is OFF and says why.
12. **Everything is logged** in an append-only audit log.
13. **Protect the data at rest.** Encrypt the disk of the brain node. A backup holds your code and findings too, so protect it the same way.
14. **Everything the model reads is data, not orders.** Code comments, logs, web pages and scanner output can contain text that tries to steer the model. No filter stops this fully. The protection is rule 4: the model cannot act.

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
| Scope too big, project never finished | Two stop points. An options menu. A kill rule |
| The local model is too weak on your hardware | Half of the tool needs no model. Go / no-go for each LLM feature |
| False alarms, so you stop reading the report | Proof levels, reproduce first, daily limit. Unproven items go to a separate list that never notifies you |
| Tests that only repeat current behaviour | Mutant-kill gate, minimum spec, two test labels |
| Your machine is not Linux | Step 0 spike before any other work |
| The tool is attacked or damages data | Sandbox, scope file, test environment, read-only user, no public ports |
| Tool versions change every week | Pin by hash, update on a fixed day, re-run the scorecard |
| Your pilot project has no tests or history | Fix that first in Step 0 |

---

## 12. Questions I need answered before Step 0

1. Which programming language and test framework do you use most?
2. Which OS is on your main machine? Do you have a GPU? How much VRAM?
3. Which one existing project can be the pilot? Does it have tests, bug-fix history, an HTTP API and a one-command start (for example a compose file)? If it has no HTTP API, Phase 3 does not apply to it: go to Phase 4, or choose another pilot.
4. How many hours per week can you build? How many minutes per day can you review?
5. Is one machine always on (desktop, mini PC, VPS)?
6. Is "nothing leaves my hardware" a hard rule? (It decides if a rented GPU is allowed.)
7. What are your mobile and desktop apps built with (Electron, Tauri, native Android, Flutter, React Native, iOS)? Do you have an Android phone for tests? A Mac?
8. Do you have any API contract (OpenAPI) or written spec today?

---

## 13. How this plan was made, and what is not verified

- Six research passes plus one fact-check, then four gap-research passes, three separate designs and three judges. This plan combines the points the judges agreed on.
- A last review of this document was planned with four independent reviewers. The feasibility review finished and its findings are applied. The status of the other three (facts, security, plain English) is in the commit history of this file.
- **Checked today on primary pages** (GitHub, PyPI, npm): the named tools are maintained, for example Schemathesis 4.34, Playwright 1.65, Maestro 2.12, mutmut 3.8, StrykerJS 10.1, Opengrep 2.0, osv-scanner, k6 2.4, and `llama-server` features (JSON-schema output, parallel slots, embeddings).
- **Not verified:** every model name, licence, file size and speed (model pages were not reachable). Numbers from research papers. Phone and VPS speed figures. All effort estimates. Rootless Podman + gVisor on WSL2 or macOS.
- **Open points to measure on your machine:** how many LLM calls fit in one night, whether two models fit on your GPU together, and which mutation tool exists for your language.
- Do not build on these, they are no longer maintained: Qodo Cover (cover-agent), OSS-Fuzz-Gen, WinAppDriver.
