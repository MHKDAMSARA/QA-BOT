"""How to fix each problem that the tool reports.

One entry per rule: what it is, why it matters, how to fix it. The text
is written here, in code, so a report gives the same advice every time
and needs no model. The local model may add a short summary on top of
the report; it reads these entries as its knowledge (see qa.publiccheck),
but it never replaces them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from qa.models import Finding, FindingKind


@dataclass(frozen=True)
class Fix:
    title: str  # a short name of the problem, for a heading
    why: str  # why it matters
    how: str  # what to do


_HEADER_FIXES: dict[str, Fix] = {
    "content-security-policy": Fix(
        "No Content-Security-Policy header",
        "Without it, a script that an attacker gets into a page (cross-site scripting) can run and read what the user sees.",
        "Send a Content-Security-Policy header. Start with \"default-src 'self'\" and add only the outside sources the site "
        "really needs. Test it first with Content-Security-Policy-Report-Only.",
    ),
    "x-content-type-options": Fix(
        "No X-Content-Type-Options header",
        "A browser may guess that a file is a script and run it, even when the server said it is text.",
        'Send "X-Content-Type-Options: nosniff" with every answer.',
    ),
    "referrer-policy": Fix(
        "No Referrer-Policy header",
        "When a user follows a link to another site, the full address of your page (with ids or tokens in it) can be sent to that site.",
        'Send "Referrer-Policy: strict-origin-when-cross-origin", or "same-origin" for a private application.',
    ),
    "x-frame-options": Fix(
        "The page can be shown inside another site",
        "Another site can show your page in a hidden frame and trick users into clicking buttons on it (clickjacking).",
        "Send \"X-Frame-Options: DENY\", or \"frame-ancestors 'none'\" in the Content-Security-Policy.",
    ),
    "strict-transport-security": Fix(
        "No Strict-Transport-Security header",
        "A user who types the address without https can be sent to a fake http copy on an open network.",
        'Send "Strict-Transport-Security: max-age=31536000; includeSubDomains" on every https answer.',
    ),
}

FIXES: dict[str, Fix] = {
    # ---- website ----
    "web.broken-page": Fix(
        "A page answers with an error",
        "Users who follow the link see an error page. Search engines also rank a site with broken links lower.",
        "Fix the link on the page that points to it, or make the page work again. For a page that moved, send a redirect (301) to the new address.",
    ),
    "web.no-answer": Fix(
        "A page gives no answer",
        "The page does not load at all. Users leave, and a page that hangs can be a sign of an overloaded or broken server.",
        "Look at the server log for this address. Check slow database queries and outside services, and add time limits to them.",
    ),
    "web.slow": Fix(
        "A page is slow",
        "Most users leave a page that takes more than a few seconds. Slow pages also rank lower in search engines.",
        "Find what takes the time: large pictures, slow database queries, or many files. Compress pictures, cache answers, and load less at the start.",
    ),
    "web.cookie": Fix(
        "A cookie is not protected",
        "A cookie without HttpOnly can be read by a script on the page. Without SameSite another site can send it along. Without Secure it can travel over plain http.",
        "Set cookies with HttpOnly, SameSite=Lax (or Strict) and, on https, Secure. In most frameworks this is one setting for the session cookie.",
    ),
    "web.no-title": Fix(
        "A page has no title",
        "The title is shown in the browser tab, in bookmarks and in search results. Screen readers read it first.",
        "Give every page a short, own <title> that says what the page is.",
    ),
    "web.image-alt": Fix(
        "Pictures without a text alternative",
        "People who use a screen reader do not know what the picture shows. Search engines cannot read it either.",
        'Add an alt text to every picture that carries meaning. A picture that is only decoration gets alt="".',
    ),
    "web.form-label": Fix(
        "Form fields without a label",
        "A screen reader cannot tell what to type into the field, and a click on the text does not move to the field.",
        'Give every field a <label for="..."> with the id of the field, or an aria-label.',
    ),
    "web.no-viewport": Fix(
        "The page is not made for phones",
        "Without a viewport setting a phone shows the page as a small desktop page. Users must zoom, and search engines rank it lower on phones.",
        'Add <meta name="viewport" content="width=device-width, initial-scale=1"> to the head of every page, and check the layout at phone width.',
    ),
    "web.mixed-content": Fix(
        "An https page loads files over plain http",
        "Browsers block such files, so parts of the page break. A file that still loads can be changed on the way.",
        "Load every file over https. Change the addresses to https:// or to addresses that start with /.",
    ),
    "web.password-http": Fix(
        "A password is sent without https",
        "Anyone on the same network can read the password on the way.",
        "Serve the whole site over https, and send the login form only to an https address.",
    ),
    "web.missing-text": Fix(
        "Something the site should show was not found",
        "The site was described as doing this, but no checked page shows it. It may be missing, broken, or only reachable after a login.",
        "Check that the part exists and that a link leads to it from the start page.",
    ),
    "web.script-error": Fix(
        "A script of the page breaks",
        "When a script breaks, buttons, menus or forms that depend on it often stop working, and the user sees no reason.",
        "Open the page with the developer tools of the browser (F12), read the error in the Console, and fix the script. "
        "If the error comes from a script of another site, load that script in a safe way or remove it.",
    ),
    "web.failed-file": Fix(
        "A file of the page does not load",
        "A picture, style or script that the page needs is missing, so the page looks or works wrong.",
        "Fix the address in the page, or put the file back on the server. The browser's developer tools (Network tab) show every failing file.",
    ),
    "web.too-wide": Fix(
        "The page is wider than the screen",
        "On a phone or tablet users must scroll sideways, and text or buttons are cut off. Search engines rank such pages lower on phones.",
        "Find the element that is too wide (a fixed width, a big picture or a table) and give it max-width: 100%, or let it wrap. "
        "Check the page at 390 px width in the developer tools.",
    ),
    "web.slow-load": Fix(
        "The page loads slowly in the browser",
        "Users wait for the page to be usable. Many leave after a few seconds.",
        "Make pictures smaller, load scripts with defer, load less at the start, and cache files. The Performance tab of the developer tools shows where the time goes.",
    ),
    "web.public-file": Fix(
        "A private file can be downloaded",
        "Files such as .env or .git/config often hold passwords, keys and the history of the code. Anyone can download them.",
        "Remove the file from the web folder, or block the path in the web server. Then change every password and key that was in it.",
    ),
    # ---- API ----
    "api.server-error": Fix(
        "The API answers with a server error",
        "A server error means the code broke. It often hides a bug that also hurts other requests.",
        "Look at the server log for this request, write a test with the same input, and fix the code so it answers with a clear error or the right result.",
    ),
    "api.no-answer": Fix(
        "The API gives no answer",
        "The request hangs or the connection breaks. Users wait and then fail.",
        "Find where the request hangs. Add time limits to database queries and outside calls.",
    ),
    "api.crash": Fix(
        "The test system stopped after a request",
        "One request was enough to make the system fall over. An attacker can do the same.",
        "Send the last request again on a test copy, read the log, and handle that input without crashing.",
    ),
    "api.wrong-shape": Fix(
        "The answer does not fit the contract",
        "Programs that use the API expect the shape of the contract. A different shape breaks them.",
        "Change the answer or the contract so they match. Add a test that checks the shape.",
    ),
    "api.undocumented-status": Fix(
        "A status that the contract does not name",
        "Programs that use the API do not know this answer and may handle it wrongly.",
        "Add the status to the contract, or change the code to answer with a status that the contract names.",
    ),
    "api.slow": Fix(
        "The API is slow",
        "Slow answers make every page and program that uses the API slow.",
        "Measure where the time goes, cache what can be cached, and fix slow database queries.",
    ),
    "api.example": Fix(
        "An example did not give the expected answer",
        "You wrote down what the right answer is, and the API gave another one. This is the clearest kind of bug.",
        "Compare the expected and the real answer in the report, then fix the code or, if the example is wrong, the example.",
    ),
    # ---- code ----
    "code.eval": Fix(
        "Code runs text as Python (eval or exec)",
        "If any part of that text comes from a user, the user can run any code on your server.",
        "Do not run text as code. For data use json.loads or ast.literal_eval; for choices use a dictionary of allowed functions.",
    ),
    "code.shell": Fix(
        "A command runs through the shell",
        "With shell=True or os.system, a value with ; or | in it can start other commands (command injection).",
        "Pass the command as a list to subprocess.run, without shell=True. Never build a command from user text.",
    ),
    "code.pickle": Fix(
        "Data is loaded with pickle",
        "Loading pickle data runs code that is inside the data. Data from a user can run any code.",
        "Use json for data from outside. Use pickle only for files that your own program wrote and nobody else can change.",
    ),
    "code.yaml-load": Fix(
        "YAML is loaded in the unsafe way",
        "yaml.load without a safe loader can build any Python object, which can run code.",
        "Use yaml.safe_load.",
    ),
    "code.no-verify": Fix(
        "Certificate checks are turned off",
        "With verify=False anyone on the network can pretend to be the server and read or change the data.",
        "Remove verify=False. For a private certificate, give the path of its file to verify=.",
    ),
    "code.secret": Fix(
        "A password or key is written in the code",
        "Everyone who can read the code or its history can read the secret. It also ends up in backups and logs.",
        "Move the secret to an environment variable or a secret store, read it at start, and change the old secret, because it is in the history.",
    ),
    "code.weak-hash": Fix(
        "A weak hash (md5 or sha1) is used",
        "These hashes can be broken. For passwords they are far too fast to guess.",
        "For passwords use a slow password hash (argon2, bcrypt, scrypt or hashlib.scrypt). For other checks use sha256.",
    ),
    "code.debug": Fix(
        "Debug mode is on in the code",
        "Debug pages show code, settings and sometimes secrets to anyone who causes an error.",
        "Turn debug mode off in production, and read it from a setting that is off by default.",
    ),
    "code.temp-file": Fix(
        "tempfile.mktemp is used",
        "Another program can create the file between the name and the use, and so read or change your data.",
        "Use tempfile.NamedTemporaryFile or tempfile.mkstemp.",
    ),
    # ---- tests ----
    "mutant": Fix(
        "A gap in the tests",
        "A small change in the code made no test fail. A real mistake at that place would also go unnoticed.",
        "Write a test for exactly this edge: the value, the comparison or the result that was changed.",
    ),
    "test": Fix(
        "A test fails",
        "The code does not do what the test expects.",
        "Run the test alone, read the message, and fix the code, or the test if it expects the wrong thing.",
    ),
}

_HEADER_NAME = re.compile(r"header ([a-z-]+)")


def fix_for(finding: Finding) -> Fix | None:
    """The advice for one finding, or None when the tool has none."""
    if finding.kind is FindingKind.MUTANT:
        return FIXES["mutant"]
    if finding.kind in (FindingKind.TEST_FAILURE, FindingKind.FLAKY_TEST):
        return FIXES["test"]
    if finding.rule_id == "web.missing-header":
        found = _HEADER_NAME.search(finding.message)
        return _HEADER_FIXES.get(found.group(1)) if found else None
    return FIXES.get(finding.rule_id)


def all_entries() -> list[tuple[str, Fix]]:
    """Every entry, for the knowledge that the model reads."""
    return [*FIXES.items(), *((f"web.missing-header {name}", fix) for name, fix in _HEADER_FIXES.items())]
