# Real-phone checks of the virtual phone

The tests in `tests/test_emulator.py` use a fake emulator. This kit starts the **real** one: the
official Android Emulator of Google with Android 14, the same virtual phone the hub uses. It does
what a person and the hub do with it and checks the result.

It is for a **desktop or laptop**, not for a server. The emulator needs a hypervisor, and most
servers, cloud machines and CI runners do not give one to their programs (no nested virtualization).

## What it needs

- An x64 processor (Intel or AMD). An ARM computer (Apple M1 and newer, Snapdragon) cannot run the phone.
- A hypervisor:
  - **Windows 10/11:** the *Windows Hypervisor Platform*. Once, as administrator:
    `dism /online /enable-feature /featurename:HypervisorPlatform /all`, then restart.
  - **Linux, WSL 2:** `/dev/kvm`, and your user in the group `kvm`.
- Python 3.12 or newer.
- About 3 GB of disk and a network for the first run (the phone, about 2 GB, is downloaded once into
  the folder of the hub, `~/.local/share/qa`, where the hub then uses it too).
- **Stop the hub first** (Ctrl+C). A check never touches a phone that is already running.

All checks together take 5 to 10 minutes (plus the download the first time).

## Run it

Windows (PowerShell, in the folder of the repository):

```powershell
powershell -ExecutionPolicy Bypass -File tests\real_phone\run.ps1
```

Linux or WSL 2 (the first time, `run.sh` says what is missing, for example):

```bash
sudo apt install python3-venv          # once, on Ubuntu or Debian
sudo usermod -aG kvm $USER             # once; then log in again (WSL: "wsl --shutdown" in Windows)
tests/real_phone/run.sh
```

Some checks only, or more rounds: `run.ps1 kill e2e`, `run.sh e2e --rounds 3` (on Windows: `-Rounds 3`).
The launchers set up their own Python environment with `uv` and the locked packages of `uv.lock`
(Windows: `%LOCALAPPDATA%\qa-bot\real-phone`, Linux: `~/.cache/qa-bot-real-phone`). The `.venv` of
the project is not touched: in WSL that folder may belong to Windows. A computer that already has
the packages can also run `python tests/real_phone/realcheck.py` directly.

## The checks

| Check | What it does | What must happen |
|---|---|---|
| `setup` | Downloads the phone with QA Bot's own code if it is not there; asks the emulator about the hypervisor | The phone is complete; the emulator can use the hypervisor |
| `phone` | Starts the phone, asks it who it is (console `avd name`, `avd path`, Android's `ro.boot.qemu.avd_name`), then stops it | It answers with `qa-phone` and this hub's AVD folder; QA Bot takes it for its own; animations are off; after Stop no process of it is left |
| `kill` | A "hub" in its own process starts the phone; the kit kills that hub by force, as Task Manager, `kill -9` or a crash would | Every process of the phone ends with the hub (on Windows by the job, on Linux and macOS by the watchdog) |
| `pages` | Clicks Start, then Stop while the start finishes, and reads the Test lab page all the time | The page follows the clicks and ends with "The virtual phone is off." |
| `crash` | Installs the test app, taps Help (it crashes), reads the screen 5 times | The crash is in Android's log; every screen read after it works |
| `e2e` | The whole way of a user: reads the app `tests/android_app`, runs its test cases on the phone | Exactly the three known faults are found, and no case is blocked |

Every check stops the phone when it ends, also after a failure or Ctrl+C. At the end comes a summary:
`PASS`, `FAIL` (with the reason), or `CANNOT RUN` when this computer cannot run the phone (then the
other checks are skipped). Exit code: 0 all passed, 1 a check failed, 2 this computer cannot run it
(or a check name is wrong).

## What it found

The first run on a real computer (5 December 2026) found these bugs; every unit test had passed:

1. The phone never started: `FATAL | Broken AVD system path`. The emulator takes an SDK folder only
   with `platforms` and `platform-tools` in it; QA Bot's had neither.
2. The emulator's home folder was never made, so it could not keep its files.
3. Android's screen reader (`uiautomator dump`) failed once right after the app crashed, and the
   case was blocked instead of finding the crash. The screen now gets three tries.
4. Stop clicked while a start finished: the page said "The virtual phone is on." next to a phone that was off.
5. On a Windows account that may not make symbolic links, the real-phone test in `tests/test_emulator.py`
   skipped itself quietly.

The first run in WSL 2 (the same day) found two more:

6. After the app crashed twice (a case that fails runs a second time), Android's "keeps stopping" dialog
   stayed over the app, also when the app was stopped and opened again, so every later case was blocked.
   QA Bot's phone now shows no such dialog (`hide_error_dialogs`); a crash is read from Android's log.
7. The quick boot of the emulator saved the phone at Stop, with that dialog open, and brought it back at
   the next Start: then every case with a tap was blocked. Every start is now a cold boot (`-no-snapshot`).

## Where it ran

| Computer | Result |
|---|---|
| Windows 11 Home, Intel i5-11400H, WHPX, Emulator 37.3.10 | All 6 checks pass with `run.ps1`, in about 6 minutes: a cold boot in 38 s, 3 processes ended with the killed hub (by the job), exactly the 3 faults in 144 s |
| WSL 2 (Ubuntu 26.04, Python 3.14, KVM) on the same PC | All 6 checks pass with `run.sh`, in about 6 minutes (the first time 3 more for the download): a cold boot in 32 s, 2 processes ended with the killed hub (by the watchdog), exactly the 3 faults in 155 s |
| Linux on a desktop, Intel Mac | Not tried |
