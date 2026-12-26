# QA Bot: user guide

How to install QA Bot on Windows, test your first app, and read the results.

- [Install](#install)
- [Test your first web app](#test-your-first-web-app)
- [Read the results](#read-the-results)
- [After you fix a bug](#after-you-fix-a-bug)
- [Test a phone app or a desktop app](#test-a-phone-app-or-a-desktop-app)
- [Daily runs and messages](#daily-runs-and-messages)
- [Update, close and remove](#update-close-and-remove)
- [When something does not work](#when-something-does-not-work)

## Install

You need 64-bit Windows 10 or 11, and Microsoft Edge or Google Chrome.

1. Get `QA-Bot-Setup-0.1.0.exe`. Look under
   [Releases](https://github.com/MHKDAMSARA/QA-BOT/releases) first. If there is no file yet,
   [make it yourself](../README.md#as-a-windows-program).
2. Double-click the file. If Windows says "Windows protected your PC", that is because the file is
   not signed. When you got it from this project, click **More info**, then **Run anyway**.
3. Click **Install**, then **Open**.

QA Bot is now in the Start menu and on the desktop. You do not need an administrator.

**Optional: the AI model.** Without it, fixed QA rules write the test cases. With it, QA Bot also
reads your description of the app and adds cases for it. Install [Ollama](https://ollama.com), run
the line below in a terminal, then close QA Bot and open it again.

```powershell
ollama pull qwen2.5:3b
```

On Linux or macOS, or to use QA Bot in a browser, see
[Run it on your computer](../README.md#run-it-on-your-computer).

## Test your first web app

> Only test apps that are yours, or that you are allowed to test. If the app keeps real data, test a copy.

1. Click **New project** and choose **Web app**.
2. Type the **Web address**. The app must be running, for example `http://localhost:3000`.
3. Write in **Description** what people do with the app, in your own words.
4. If the app has a login, type a **Test account**. Use an account with made-up data.
5. Choose the screens: desktop, tablet, phone.
6. Tick **QA Bot may send its forms** if you want forms and the login tested. Without it, QA Bot only
   looks: pages, links, layout, speed and field limits.
7. Click **Create the project and read the app**. QA Bot opens the pages and writes the test cases.
8. Look at **Test cases** if you like. Double-click a cell to change it.
9. Click **Run all tests**. The **Live** page shows what QA Bot is doing.

![The form for a new project](images/new-project.jpg)

## Read the results

![The overview of a project](images/project.jpg)

| You see | It means |
| --- | --- |
| Blue, a check mark | The test passed. |
| Red, a cross | The test failed. |
| Not run | The test could not be done. It is not counted in the pass rate. |
| **To fix** | The open bugs, the worst first. |
| **What changed** | What is different from the run before. |
| **Not tested** | What QA Bot did not look at. Check these by hand. |

Click a bug to see its steps, what was expected, what happened, and pictures.

![A bug report](images/bug.jpg)

To give the results to somebody else, open a run and click **Excel** or **Report**.

## After you fix a bug

1. Click **Run failed tests** (the button says how many). Only the tests that fail now run again.
2. A bug closes itself when its test passes.
3. If you added or changed pages, open **Settings** and click **Read the app again** first.

## Test a phone app or a desktop app

| App | What you need | How |
| --- | --- | --- |
| Android (`.apk`) | QA Bot's virtual phone: **Test lab → Get the virtual phone**, once, about 2 GB | **New project → Mobile app** |
| Windows or Linux program | [Docker Desktop](https://www.docker.com/products/docker-desktop/), running | **New project → Desktop app** |

**Test lab** shows what your computer can test now. Apps for iPhone and Mac cannot be tested.

## Daily runs and messages

- **Every day by itself:** open the app's **Settings**, choose the days and a time under
  **Runs by itself**, and click **Save**. QA Bot must be open and the computer on.
  To start it with Windows, run the Setup file again and tick **Start QA Bot with Windows**.
- **A message about the result:** open **Messages** and set up Telegram or email. The page shows
  each step. Nothing is sent until you set it up.

## Update, close and remove

- **Update:** run the new Setup file. Your projects and results stay.
- **Close:** close the window. While a test runs, or when daily runs are on, QA Bot goes on next to the
  clock. To end it, right-click its icon there and choose **End QA Bot**.
- **Remove:** Windows **Settings → Apps → QA Bot → Uninstall**. Your projects and results are kept in
  `.local\share\qa` in your user folder. Delete that folder too if you do not want them any more.

## When something does not work

| Problem | What to do |
| --- | --- |
| A login page opens | Hold the **Space** key until you are in. |
| "QA Bot needs the Microsoft Edge WebView2 Runtime" | Install "WebView2 Runtime" from Microsoft, then open QA Bot again. |
| Every test fails at once | Check that your app is running, and open its address in a browser. |
| "No password is kept for the test account" | Open the app's **Settings** and type the password again. |
| The pages behind the login are missing | Check the test account and that QA Bot may send forms. Both are given when you make the project. |
| **Desktop app** cannot be chosen | Start Docker Desktop, then open the page again. |
| The AI model is "Not set" in **Test lab** | Run `ollama pull qwen2.5:3b`, then close and open QA Bot. |
| Something else | Look in `.local\share\qa\app.log` in your user folder, and open an [issue](https://github.com/MHKDAMSARA/QA-BOT/issues). Do not post passwords. |

More: [every command and setting](reference.md) · [put QA Bot on a server](../deploy/README.md)
