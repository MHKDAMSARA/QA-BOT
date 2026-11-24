# QA Bot designs (milestone M0)

Clickable designs of every screen of the new QA Bot, with sample data. They are plain HTML, CSS and JavaScript: no build step, no outside fonts or scripts, and nothing is sent anywhere.

## Open them

- Double-click `index.html`. It lists every screen, with a desktop and a phone picture.
- Or serve the folder: `python -m http.server 8790 --bind 127.0.0.1 --directory design`, then open <http://127.0.0.1:8790/>.
- "Phone view" on `index.html` shows a screen at phone size, inside a phone frame.

## Screens

| File | Screen |
| --- | --- |
| `splash.html` | The animated first screen. It opens the home page. |
| `home.html` | "What do you want to test today?": web, mobile, desktop or tablet. |
| `new-test.html` | Five steps: the app, what it does, the devices, the test plan, start. `?type=mobile` and `?step=3` work. |
| `test-cases.html` | The test cases in a sheet like Excel: cells, arrow keys, edit, import, export, "Ask AI for more". |
| `live.html` | The live testing room: the AI tests Demo Hotel on a phone, tablet or desktop. |
| `results.html` | The results of a run: pass rate, by feature, by device, history, AI summary, bugs. |
| `bug.html` | A bug report: steps, expected and actual, step pictures, logs, likely fix. |
| `bugs.html` | The bug board. Drag a card to change its status. |
| `reports.html` | The PDF test summary report and the Excel file. |
| `lab.html` | The test machines on the VPS, all in Docker. |
| `projects.html` | Every app that is tested. |
| `style.html` | Colours, status colours, type, buttons, icons and motion. |

## Notes

- Motion follows the computer: when Windows (or another system) asks for less motion, the pages are still and a small note offers to turn animations on. The "Animations" switch on `index.html`, or `?motion` in an address, turns them on; the choice is kept in this browser.
- Add `?still` to an address to turn all motion off for one page (the pictures in `shots/` use it).
- `shots/` holds the pictures on `index.html`. They were made with the tool's own browser driver (`src/qa/devtools.py`), with real phone emulation.
- Status colours always come with an icon and a word. In one bar the order is passed, blocked, failed, so red is never next to green (checked for colour-blind safety).
- The fonts are the computer's own (Segoe UI on Windows). The real app will ship Inter and JetBrains Mono.
