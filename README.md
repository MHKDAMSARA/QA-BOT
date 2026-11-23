# Local QA tool

A local QA pipeline for your own code. Proven tools do the checking: your
tests, a coverage tool and security scanners. Code controls every step.
The tool stores the results in one SQLite file and shows you only what is
new. The full plan, with all phases and safety rules, is in
[PLAN.md](PLAN.md). This version is the first part of Phase 1. It needs no
model and no GPU.

## What works in this version

- `qa run` makes a clean copy of one commit (tracked files only, so a
  local `.env` file is never in the copy) and works only on that copy.
- It runs the tests of a Python project with pytest, with coverage.
- It runs every failed test again alone. A test that fails every time in
  the same way is "reproduced". A test that passes on a rerun is "flaky".
- It runs the scanners from `qa.toml` and reads their SARIF files.
- Secrets found by the secret scanner are never stored. They are masked
  in every text before it is stored.
- Every finding has a stable ID. A second run on the same commit shows
  zero new items.
- It writes a report as Markdown and as one HTML file. The report has a
  "not tested, and why" section and says how strong the sandbox was.
- Every stage writes a line to an append-only audit log in the store.
- `qa doctor` shows what the machine has and what is ON or OFF.

## Install

You need Python 3.12 or newer, [uv](https://docs.astral.sh/uv/) and git.

```
uv sync
```

Then use `uv run qa ...`, or activate `.venv` and use `qa ...`.

## Commands

Write a `qa.toml` template into a project (an existing file is never changed):

```
qa init ~/code/my-project
```

Show the machine, the tools that were found, and what is ON or OFF:

```
qa doctor
```

Test and scan one commit of a project:

```
qa run --project ~/code/my-project --commit HEAD --trigger manual
```

Print the report of the last finished run again (`--run 3` picks a run,
`--format` is `text`, `md` or `html`):

```
qa report --project ~/code/my-project --format md
```

Read `qa.toml` before the first run. The default sandbox is `podman`, and
you must set `sandbox.image` to a container image that holds your test
tools. The tool never changes from `podman` to `none` by itself. With
`backend = "none"` the commands run directly on your machine, and every
report says "not isolated".

## Exit codes of `qa run`

| Code | Meaning |
|---|---|
| 0 | The run finished. Nothing new was found. |
| 1 | The run finished. There are new findings. |
| 2 | The pipeline failed (no config, not a git repository, sandbox not available, a failed self-check, an error in the tool). |

The other commands end with 0, or with 2 and one sentence that says why.

## Where the data is

Everything is under one folder: `$QA_HOME`, or `~/.local/share/qa` if
`QA_HOME` is not set. The tool writes nothing into your project.

| Path | Content |
|---|---|
| `qa.sqlite` | the store: runs, results, findings, audit log |
| `reports/` | `run-<id>.md`, `run-<id>.html`, `latest.md`, `latest.html` |
| `out/` | raw tool output, one folder per run |
| `work/` | the clean copy of the commit; removed at the end of the run |

The `out/` folder holds raw output of your tests and scanners. It is not
masked and can hold a secret. Protect `$QA_HOME` like your code. Old
folders in `out/` are not removed yet.

Good to know: files marked `export-ignore` in `.gitattributes` are not in
the clean copy, because the copy is made with `git archive`.

## Not built yet

- The fetch step with the allow-list proxy (dependencies, scanner rules
  and the vulnerability database must already be in the sandbox image).
- The git hook, the queue service and the nightly timer. Runs start by hand.
- The report page for the phone, and the push message.
- Backup of the store, and a rule for how long old files are kept.
- All LLM steps (labels, explanations, chat).
- Everything after Phase 1 of the plan.
- `qa doctor` only looks for the tools. It does not start a container.

## Not tested on a real machine yet

- The podman runner and the gVisor runtime. They were tested only with a
  fake process starter. The two sandbox self-checks never ran in a real
  container.
- The real scanners (opengrep, semgrep, osv-scanner, betterleaks,
  gitleaks). Their default command lines are not checked against the
  real tools. The tests use small fake scanners.

Do Step 0 of the plan first. The small scripts for it, and how to use
them, are in [scripts/step0/README.md](scripts/step0/README.md).
