# QA Bot

**An AI QA engineer for web apps that runs on your own machine.**

![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-2f80ed)
![Local AI with Ollama](https://img.shields.io/badge/AI-local%20(Ollama)-56ccf2)
![Dependencies: pydantic and typer](https://img.shields.io/badge/dependencies-2-16a34a)
![License: MIT](https://img.shields.io/badge/license-MIT-0f2a47)

Give QA Bot the address of a web app. It reads every page, writes the test cases a QA
engineer would write, runs them in a real browser at desktop, tablet and phone size,
and reports every bug with its steps, the expected and the actual result, and a picture
of every step. The AI model runs locally, so the app's data never leaves your machine.

![The projects: every app under test, with its newest run](docs/images/home.jpg)

## What it does

1. **Reads the app.** It opens the pages like a visitor and writes down every form,
   field, button and link. Reading never sends a form, except the login: with a test
   account, and your permission to send forms, it logs in and reads the pages behind the
   login too (up to 10). There it never presses buttons such as Delete, Pay or Log out,
   and never sends the forms of the account settings. Use a test copy of your app.
2. **Writes the test plan.** Fixed QA rules write the cases that every app needs:
   - each page opens without script errors or missing files, fits the screen, has
     working links, alt texts and labels, and loads fast;
   - a form takes valid data and refuses each empty required field and a wrong email;
   - a field keeps its length limit;
   - a login refuses a wrong password and works with the test account.
   - with a second test account: pages that are refused to that user stay refused. On
     **Who sees what** you see which pages, and which data behind refused pages, the second
     user gets too, and mark what they must not see. That gets a test, and a bug while it is open.

   The local model reads your description of the app and adds cases for its own
   journeys. The cases are shown in a sheet like Excel: you can edit a cell, turn a case
   off, or filter.
3. **Runs the tests, live.** A headless Edge, Chrome or Chromium does every step. It clicks
   like a mouse, so a button that something else covers fails the same way it does for a
   user. While it works, the **Live** page shows the screen of the test browser (a
   screencast, several pictures a second) in a browser or phone frame, with the address,
   a marker where it clicks, the step it is doing and the steps of the case. A picture of
   every step is saved. A case that fails is run once more: when the second try passes,
   it is marked as flaky, not as a bug.
4. **Reports.** A bug gets its steps, the expected and the actual result, the pictures,
   and what the browser saw (script errors, failed files, data sent, the server's
   answers). Bugs have states (new, confirmed, fixed, retest, closed), and a bug closes
   itself when its test passes again. Each run can be downloaded as an Excel workbook
   (Summary, Test cases, Test run, Bugs) or printed as a report.

Everything about one app is in its project: **Overview, Test cases, Runs, Live, Bugs,
App map** and, for a web app, **Website audit**.

The first page says which bugs to **fix first**. The overview of a project says **what changed** since the
run before, and what was **not tested**: a pass rate of 100% counts only the tests that ran.
After you fix a bug, **Run failed tests** runs only what fails now, and the numbers of the project count all tests again.

| A project: its newest run, open bugs and facts | Watching a run live |
| --- | --- |
| ![The overview of a project](docs/images/project.jpg) | ![A run, live](docs/images/run-live.jpg) |
| **The results of a run** | **A bug report** |
| ![Results](docs/images/results.jpg) | ![A bug](docs/images/bug.jpg) |

The pictures are from a real run against `tests/studio_app.py`, a small app with five
faults put in on purpose. QA Bot found all five, on desktop and on phone, and no other.

## Run it on your computer

You need Python 3.12 or newer and Edge, Chrome or Chromium. For the AI part you also
need [Ollama](https://ollama.com) with a small model. Without a model, the fixed QA rules
still write and run a full test plan.

```bash
python -m pip install uv
python -m uv sync
ollama pull qwen2.5:3b            # optional: the model that adds cases from your description
python -m qa hub token            # prints your login token once
python -m qa hub serve --model qwen2.5:3b
```

Open <http://127.0.0.1:8765>. A 5-second intro video plays; hold **Space** (on a phone: touch and hold)
to come in, then click **New test**. The hub
listens on this machine only. To put it on a server, see [deploy/README.md](deploy/README.md).

## How it works

```text
your browser ──► hub (Python standard library HTTP server: login, CSRF, strict CSP)
                  │
                  ├── pages of the AI QA engineer (qa/studio/web.py) + one script (/static/app.js)
                  │
                  └── worker thread, one job at a time (qa/studio/worker.py)
                        ├── read the app     qa/studio/explore.py
                        ├── write the plan   qa/studio/plan.py (rules), qa/studio/ai.py (local model)
                        └── run the cases    qa/studio/run.py ─► qa/studio/browse.py ─► qa/devtools.py ─► headless browser
                                                                    (own WebSocket and DevTools protocol client)
data: one SQLite file (projects, pages, cases, runs, results, steps, bugs, events) and the step pictures
```

The checks have fixed meanings and code decides them. For example, "rejected" passes
when the form shows an error or is not sent. It fails when the form was sent without
any error message, or when the server crashed. The model only writes cases. Its answers
are checked against the real elements of the page, and a case that names something that
is not there is dropped.

## Security and safety

- **Read-only unless you say the app is yours.** Steps that send a form run only after
  you confirm that you own the app or are allowed to test it. Test a copy of the app when
  its forms change real data. Payments with real money are never made.
- **A network guard.** The tested page may load files from public sites, but it cannot
  reach any other address of this machine or of the private network: the hub, the model
  server, `169.254.169.254`. Only the tested app itself may be local.
- **A local model only.** The model server must be on `127.0.0.1`; any other address is
  refused. The test password goes only into the login field. It never goes to the model,
  a picture or a report.
- **A hardened hub.** It needs a login token (stored as a scrypt hash), and every change
  needs a session secret (CSRF) and an Origin check. The policy is strict: the pages of
  the AI QA engineer load only the tool's own script, with no inline script or style.
  Every text from an app, a page or the model is escaped.
- **Few dependencies.** Only pydantic and typer. The browser driver, the web server and
  the Excel writer use only the Python standard library.

## Desktop apps (Docker)

QA Bot also tests desktop programs: Linux programs (`.AppImage`, `.deb`, `.py` and
others) and Windows programs (`.exe`, `.msi`) in Wine. Upload the file on **New test →
Desktop app**. Every test case gets a fresh Docker container (`qa/lab`) with:

- a virtual 1280 × 800 screen (Xvfb) and a small window manager,
- no network, at most 2 CPUs, 2 GB of memory and 512 processes, no extra rights,
  and a user without rights for the app,
- `qa-screen`, a small helper that lists the windows, reads the words on the screen with
  Tesseract OCR, takes pictures, and clicks and types with xdotool.

![A Windows program tested live in the Wine machine](docs/images/desktop-live.jpg)

QA Bot reads the first screen of the app and writes the cases of every desktop app (it
starts, fits the screen, keeps running, has a title, closes with its close button), one
case for every safe button on the screen, and an empty-form case when there are fields.
A crash, an error window or a form that takes empty fields becomes a bug, with a picture
of every step and the last lines the app wrote.

```bash
python -m qa lab check            # is Docker there, which machines are built, can Android run
python -m qa lab build linux      # optional: a machine is also built on first use (about 0.9 GB)
python -m qa lab build windows    # the Wine machine (about 4.5 GB)
```

Both machines are stages of one Dockerfile (`qa/lab/images/desktop`). Their image tags
are made from the files, so a new version of the tool builds new machines by itself, and
a change of the small helper builds in seconds. A build that the network stops is tried
again.

On Windows this needs Docker Desktop with WSL 2 (and the Virtual Machine Platform
feature). Two test apps have the same two known faults, a crash on Help and a form that
takes empty fields: `tests/desktop_app.py` (Python with Tk) and `tests/windows_app.c`
(a Win32 program, compiled with mingw-w64 in a container). `tests/test_lab.py` runs each
in its real machine and checks that exactly those two faults are found: on the Windows
11 PC with Docker Desktop, 9 cases ran in about 90 seconds on Linux and in Wine.

## Mobile apps (Android)

QA Bot tests an Android app (`.apk`) on its own **virtual phone**: the official Android
Emulator of Google with Android 14 (Google APIs, 1080 × 2400). **Test lab → Virtual phone**
gets it once from Google (about 2 GB; each file is checked against the size and SHA-1 in
Google's own list) and makes the phone in the folder of the hub. It starts by itself, with
no window, when a test needs it; **Reset** makes it fresh again. Then **New project →
Mobile app** takes the `.apk`. The emulator needs a hypervisor: on Windows the *Windows
Hypervisor Platform* (once, as administrator:
`dism /online /enable-feature /featurename:HypervisorPlatform /all`, then a restart), on
Linux KVM. The Test lab page says what is missing.

A real phone works too, as an extra: the Test lab page gets the platform-tools of Google
and pairs a phone by Wi-Fi (Android 11 or newer) or shows the steps for a USB cable.

QA Bot installs the app, clears its data before every test case, opens it and reads the
screen as the UI tree of Android (every text, field and button with its place). The rules
of every Android app: it opens, keeps running, every button has a label for TalkBack,
touch targets are at least 48 dp, the Back button works; then every button of the first
screen, and an empty form. A crash comes with the exception from the crash log of
Android. The live view shows the phone screen in a phone frame.

It touches only the app under test, and it refuses to clear an app that was on the
phone before QA Bot installed it (that app may hold real data). A run uses only the
phone where QA Bot installed the app (found again by its own serial number when it comes
back under a new Wi-Fi address), never another connected phone. Deleting the project
removes the app from that phone when it is connected (the Test lab page says what was done).
Just before every tap QA Bot reads the screen again and checks that the window with the
focus is the app's; a dialog of Android over it is never tapped. Use a test phone: the app
gets every permission it asks for, as in any automated test. The test app
`tests/android_app` (built with the Android SDK in Docker, no Gradle) has three known
faults: a crash on Help, a form that takes empty fields, a star button without a label.

## On a small server

Only one job runs at a time, with one browser. A 3B model needs about 2.5 GB of memory
and a 7B model about 5 GB. On a server with 12 GB that also runs other services, use a 3B
model. The **Machines** page shows what the computer can test right now: the browser,
the memory, the model server, and whether Android or Docker are there.

## Not built yet

- **Android on a server.** The virtual phone needs a hypervisor, and most servers do not
  give one. The plan there is Android in Docker (redroid) on a Linux server whose kernel
  has the binder module (`qa lab check` tells). iPhone, iPad and Mac apps need a Mac, so
  they are not planned.
- **Desktop apps, more of them.** The model does not write desktop cases yet; the cases
  come from the fixed rules. Typing into fields is not planned by the rules yet. Wine is not
  Windows: big .NET (WPF) programs and games may not run. A `.deb` package gets no extra
  packages (the machine has no network); the common libraries of desktop apps (GTK 3, NSS)
  are in the machine.
- **Complex widgets.** The rules read standard HTML forms. For custom widgets (date
  pickers, sliders), the cases come from the model as far as it can see them on the page.

## Also in this repository

- **Code checks** (`qa run`): your tests, coverage, security scanners, mutation testing,
  API tests against a test copy of your app, and a review list. It has its own pages in
  the hub.
- **Website audit:** a read-only check of any public website (links, phone layout,
  security headers), which visitors can use without a login.

All the commands are in [docs/reference.md](docs/reference.md), and the original plan
with its safety rules is in [PLAN.md](PLAN.md).

## Tests

```bash
python -m pytest
```

The tests of the AI QA engineer run a real browser against a small app with known faults
(`tests/studio_app.py`). They check that exactly those faults are found and nothing else.
The browser tests are skipped when no browser is installed.

## License

MIT. See [LICENSE](LICENSE).
