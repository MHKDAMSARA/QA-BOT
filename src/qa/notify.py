"""A push message to your phone when a queued or nightly run ends.

PLAN.md, section 7, Phase 1: "A push message (ntfy, with an access token)
says only 'run finished, N items'."

Rules:

* Nothing is sent unless YOU wrote the address of your ntfy topic into
  qa.toml. The address is the only place a message goes to.
* The message has no project name, no file name, no finding and no code.
  It is a fixed sentence with one number.
* The address must use https. Plain http is only allowed for a server on
  this machine. A redirect is not followed: it could carry your access
  token to another server.
* The access token is read from the environment (QA_NTFY_TOKEN). It is
  never written to a file by this tool.
* A message that cannot be sent is a problem line, never a failed run.
"""

from __future__ import annotations

import http.client
import ipaddress
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

TOKEN_ENV = "QA_NTFY_TOKEN"
TIMEOUT_S = 15.0
FAILED_TEXT = "QA run failed. Look at the report on the machine."


class NotifyError(Exception):
    """The message could not be sent. The text is one simple sentence."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _is_this_machine(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_url(url: str) -> str:
    """The address of the topic, checked. Raises NotifyError."""
    try:
        parts = urllib.parse.urlsplit(url.strip())
        parts.port  # noqa: B018 - reading it checks the port
    except ValueError:
        raise NotifyError("The ntfy address in qa.toml is not a valid address.") from None
    host = parts.hostname or ""
    if parts.scheme not in ("https", "http") or not host or parts.path in ("", "/"):
        raise NotifyError("The ntfy address must look like https://your-server/your-topic.")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise NotifyError("The ntfy address must not hold a user name, a password or a question mark.")
    if parts.scheme == "http" and not _is_this_machine(host):
        raise NotifyError("The ntfy address must start with https://. Plain http is only for a server on this machine.")
    return urllib.parse.urlunsplit(parts)


def message_for(failed: bool, new_findings: int | None) -> str:
    """The whole text of the message. It holds no detail of the project."""
    if failed:
        return FAILED_TEXT
    return f"QA run finished: {int(new_findings or 0)} new item(s)."


def send(url: str, text: str, token: str | None = None, timeout: float = TIMEOUT_S) -> None:
    """Post one message to the ntfy topic. Raises NotifyError."""
    address = check_url(url)
    token = token if token is not None else (os.environ.get(TOKEN_ENV) or None)
    headers = {"Content-Type": "text/plain; charset=utf-8"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(address, data=text.encode("utf-8"), headers=headers, method="POST")
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            status = int(response.status)
            response.read(4096)
    except urllib.error.HTTPError as err:
        raise NotifyError(f"The ntfy server refused the message (status {int(err.code)}).") from None
    except (OSError, http.client.HTTPException):
        raise NotifyError("The ntfy server did not answer.") from None
    if status >= 300:
        raise NotifyError(f"The ntfy server refused the message (status {status}).")
