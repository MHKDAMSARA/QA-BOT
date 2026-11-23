# Local QA tool

A local QA pipeline. Proven tools do the checking, code controls every step,
and you review a short list. The full idea and the build plan are in
[PLAN.md](PLAN.md). This version is **Phase 1: the daily run, with no LLM**.

## What works now

- `qa run` makes a clean copy of one commit (tracked files only), runs the
  scanners and the tests, runs every failed test again alone, and stores
  the results in one SQLite file.
- It shows only what is **new** since the last run. A second run on the
  same commit shows zero new items.
- Every item has a proof level. A failed test that fails again the same way
  is "reproduced". One that passes when run again is "flaky".
- Secrets found by the secret scanner are never stored. Their text is
  masked in every message before it is saved.
- A Markdown and an HTML report, with a "Not tested, and why" section.
- `qa doctor` looks at the machine and says what is ON and OFF.

## Install

```
pip install uv
uv sync
```

## Use

Activate the environment first, so `python` is the one with pytest:

```
.venv\Scripts\activate          (Windows)
source .venv/bin/activate       (Linux, macOS)
```

| Command | What it does |
|---|---|
| `python -m qa doctor` | Shows your machine and what is ON / OFF |
| `python -m qa init PATH` | Writes a `qa.toml` template into a project |
| `python -m qa run --project PATH` | Tests and scans the last commit of the project |
| `python -m qa report --project PATH --format md` | Shows the last report again |

On Linux and macOS you can also type `qa` in place of `python -m qa`.
On Windows the `qa.exe` starter can be blocked by an Application Control
policy. `python -m qa` always works.

The project must be a git repository with at least one commit, and
`qa.toml` must be committed. The tool tests the **commit**, not your
working folder.

Exit codes of `qa run`: `0` = finished, nothing new. `1` = finished, new
findings. `2` = the tool itself could not run.

## Where the data is

Everything is under `QA_HOME` (default: `~/.local/share/qa`): the store
`qa.sqlite`, the raw tool output in `out/`, the reports in `reports/`.
The tool writes nothing into your project. The store and the reports hold
your findings: keep them private.

## Tests of the tool

```
python -m pytest
```

## Honest limits

**Tested:** on Windows 11 and on Linux, with Python 3.13, with the sandbox
set to `none`.

**Written but never run with the real program:**

- The podman / gVisor sandbox (Linux only). Its command line is checked
  with a fake starter only.
- The default commands of the scanners (opengrep, semgrep, osv-scanner,
  betterleaks, gitleaks). They are written from the tools' documentation.
  Check them once on your machine, or set your own in `qa.toml`.
  A scanner that is not installed is listed under "Not tested".

**With `backend = "none"` nothing is isolated.** Tests and scanners run on
your machine with your user. Use it only for code you trust. The report
says this on every run.

**Not built yet:** the fetch step with its allow-list proxy, the git hook
and queue service, the nightly timer, the report page for the phone and
the push message, backup and retention, the Step 0 scripts, all LLM steps,
and everything after Phase 1 in PLAN.md.

**Only Python projects with pytest** can be tested in this version.
