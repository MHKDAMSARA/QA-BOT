"""A small web app with known faults, for the tests of the AI QA engineer (qa.studio).

Pages: a home page, a contact form, a login form and a thanks page. The faults:

* the contact form has ``novalidate`` and the server takes anything, so an empty
  name or a wrong email is accepted (two bugs that the rules must find);
* the message field has maxlength=50, which works (no bug);
* a picture on the home page has no alt text, and one link leads to a missing page;
* the login refuses a wrong password correctly; test / Secret-123 logs in.
"""

from __future__ import annotations

import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

USER, PASSWORD = "test", "Secret-123"

_STYLE = "<style>body{font-family:sans-serif;margin:20px} img{width:120px;height:60px;background:#ccd}</style>"
_HOME = f"""<!doctype html><html><head><title>Shop | Home</title><meta name=viewport content="width=device-width">{_STYLE}</head>
<body><h1>Welcome</h1><img src="/pic.svg"><p><a href="/contact">Contact</a> <a href="/login">Log in</a> <a href="/old-page">Old page</a></p></body></html>"""
_CONTACT = f"""<!doctype html><html><head><title>Contact</title><meta name=viewport content="width=device-width">{_STYLE}</head>
<body><h1>Contact us</h1><form method="post" action="/contact" novalidate>
<label for="name">Name</label> <input id="name" name="name" required>
<label for="email">Email</label> <input id="email" name="email" type="email" required>
<label for="msg">Message</label> <textarea id="msg" name="message" maxlength="50"></textarea>
<button type="submit">Send</button></form><p><a href="/">Home</a></p></body></html>"""
_LOGIN = f"""<!doctype html><html><head><title>Log in</title><meta name=viewport content="width=device-width">{_STYLE}</head>
<body><h1>Log in</h1>{{message}}<form method="post" action="/login">
<label for="user">User name</label> <input id="user" name="user" required>
<label for="pw">Password</label> <input id="pw" name="password" type="password" required>
<button type="submit">Log in</button></form><p><a href="/">Home</a></p></body></html>"""
_THANKS = "<!doctype html><html><head><title>Thanks</title></head><body><h1>Thank you, we got your message.</h1></body></html>"
_ACCOUNT = "<!doctype html><html><head><title>Account</title></head><body><h1>Your account</h1><p>Hello test.</p></body></html>"
_PIC = '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="60"><rect width="120" height="60" fill="#9ab"/></svg>'


class _App(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def _send(self, status: int, body: str, kind: str = "text/html; charset=utf-8", location: str = "") -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        if location:
            self.send_header("Location", location)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        path = urllib.parse.urlsplit(self.path).path
        pages = {"/": _HOME, "/contact": _CONTACT, "/login": _LOGIN.replace("{message}", ""), "/thanks": _THANKS, "/account": _ACCOUNT}
        if path in pages:
            self._send(200, pages[path])
        elif path == "/pic.svg":
            self._send(200, _PIC, "image/svg+xml")
        else:
            self._send(404, "<!doctype html><title>Not found</title><h1>Not found</h1>")

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))
        path = urllib.parse.urlsplit(self.path).path
        if path == "/contact":
            self._send(303, "", location="/thanks")  # the fault: nothing is checked
        elif path == "/login":
            if form.get("user", [""])[0] == USER and form.get("password", [""])[0] == PASSWORD:
                self._send(303, "", location="/account")
            else:
                self._send(200, _LOGIN.replace("{message}", '<p class="error" role="alert">Wrong user name or password.</p>'))
        else:
            self._send(404, "Not found")


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: object, client_address: object) -> None:
        pass  # the browser closes connections early; that is not a fault of the app


def start() -> tuple[ThreadingHTTPServer, str]:
    server = _Server(("127.0.0.1", 0), _App)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/"
