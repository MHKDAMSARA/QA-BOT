"""The scope file: the systems that the tool may send requests to.

PLAN.md, section 7, Phase 3, and section 9, rules 1 and 2:

* Only your own systems. Never production by default.
* The scope file is yours. It is NOT read from the commit that is tested:
  a commit must not be able to add a host. It lives in the tool folder
  (``scope/<project>.toml``) and you change it with an editor.

What the file says:

* ``environment``: a name for the test environment. A name that says
  "production" is refused. This is a guard against a mistake, not a proof.
* ``[[target]]``: one base address the tool may call. For a host NAME the
  file must also give the addresses that the name must point to. If the
  name points somewhere else at run time, nothing is sent.
* A target that is not on this machine needs a ``proof``: a text that the
  tool must find in a file on that target before every run. So you can
  only test a system where you can put a file.
* ``deny``: hosts that must never be touched, also when a target names them.
* ``[limits]``: how many requests per second and per run.
"""

from __future__ import annotations

import fnmatch
import hashlib
import ipaddress
import re
import tomllib
import urllib.parse
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

PROOF_PATH = "/.well-known/qa-proof.txt"
MIN_PROOF_CHARS = 16
LOCALHOST = "localhost"
_PROD_WORD = re.compile(r"(?<![a-z])(prod|production|live)(?![a-z])")
_HOST = re.compile(r"[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?")


class ScopeError(Exception):
    """The scope does not allow this, or the scope file is not valid. One simple sentence."""


class LimitReached(ScopeError):
    """The number of requests that the scope file allows for one run is used up."""


def _ip(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_url: str
    # For a host NAME (not "localhost"): the addresses that the name must point to.
    addresses: list[str] = Field(default_factory=list, max_length=8)
    # For a target that is not on this machine: the text of the proof file on the target.
    proof: str = ""

    # Filled from base_url by the check below.
    scheme: str = ""
    host: str = ""
    port: int = 0
    prefix: str = ""  # "" or "/api": every request path is put behind it

    @model_validator(mode="after")
    def _check(self) -> Target:
        try:
            parts = urllib.parse.urlsplit(self.base_url.strip())
            port = parts.port
        except ValueError:
            raise ValueError("base_url is not a valid address") from None
        host = (parts.hostname or "").lower()
        if parts.scheme not in ("http", "https") or not host:
            raise ValueError("base_url must start with http:// or https:// and name a host")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise ValueError("base_url must not hold a user name, a password, a question mark or a #")
        if _ip(host) is None and _HOST.fullmatch(host) is None:
            raise ValueError("base_url has a host name with a character that is not allowed")
        prefix = parts.path.rstrip("/")
        if any(part in (".", "..") for part in prefix.split("/")) or "\\" in prefix or "%" in prefix:
            raise ValueError("the path in base_url must be a plain path")
        self.scheme, self.host, self.prefix = parts.scheme, host, prefix
        self.port = port or (443 if parts.scheme == "https" else 80)

        addresses = [_ip(text.strip()) for text in self.addresses]
        if any(address is None for address in addresses):
            raise ValueError("addresses must be IP addresses")
        self.addresses = [str(address) for address in addresses]
        literal = _ip(host)
        if literal is not None:
            if self.addresses and self.addresses != [str(literal)]:
                raise ValueError("base_url is an IP address already, so addresses must be empty")
            self.addresses = [str(literal)]
        elif host != LOCALHOST and not self.addresses:
            raise ValueError("a host name needs addresses: the IP addresses that the name must point to")
        elif host == LOCALHOST and any(not ipaddress.ip_address(a).is_loopback for a in self.addresses):
            raise ValueError("localhost can only point to this machine")
        for address in self.addresses:
            checked = ipaddress.ip_address(address)
            if checked.is_unspecified or checked.is_multicast or checked.is_link_local:
                raise ValueError("an address of this kind cannot be a target")
            # Plain http is fine on this machine and inside your own network
            # (also a private network such as a VPN). Not on the open internet.
            if parts.scheme == "http" and checked.is_global:
                raise ValueError("a target on the internet must use https")
        if not self.is_local and len(self.proof.strip()) < MIN_PROOF_CHARS:
            raise ValueError(
                f"a target that is not on this machine needs a proof text of {MIN_PROOF_CHARS} or more characters"
            )
        self.proof = self.proof.strip()
        return self

    @property
    def is_local(self) -> bool:
        """True when every address of the target is this machine."""
        if self.host == LOCALHOST and not self.addresses:
            return True
        return bool(self.addresses) and all(ipaddress.ip_address(a).is_loopback for a in self.addresses)

    @property
    def origin(self) -> str:
        """Scheme, host and port, for messages. It holds no path and no secret."""
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{self.scheme}://{host}:{self.port}"


class Limits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requests_per_second: float = Field(default=5.0, gt=0, le=100)
    max_requests: int = Field(default=500, ge=1, le=100_000)  # for one run


class Scope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    environment: str = Field(min_length=1, max_length=60)
    target: list[Target] = Field(min_length=1, max_length=10)
    deny: list[str] = Field(default_factory=list, max_length=200)
    limits: Limits = Field(default_factory=Limits)

    @model_validator(mode="after")
    def _check(self) -> Scope:
        if _PROD_WORD.search(self.environment.lower()):
            raise ValueError("environment names production. This tool tests only a test environment")
        patterns = [pattern.strip().lower() for pattern in self.deny if pattern.strip()]
        for target in self.target:
            names = [target.host, *target.addresses]
            if any(fnmatch.fnmatchcase(name, pattern) for name in names for pattern in patterns):
                raise ValueError(f"the target {target.origin} is on your deny list")
        self.deny = patterns
        return self


def scope_file(scopes_dir: Path, project: str) -> Path:
    """The scope file of one project. Only simple characters of the name are used."""
    slug = "".join(ch if ch.isascii() and (ch.isalnum() or ch in "._-") else "_" for ch in project)[:40]
    digest = hashlib.sha256(project.encode("utf-8", "replace")).hexdigest()[:8]
    return scopes_dir / f"{slug.strip('.') or 'project'}-{digest}.toml"


def load_scope(path: Path) -> Scope:
    """Read and check the scope file. Raises ScopeError with one sentence."""
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError:
        raise ScopeError(f'There is no scope file: {path}. Use "qa scope init", then write your test system into it.') from None
    except OSError:
        raise ScopeError(f"The scope file cannot be read: {path}.") from None
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise ScopeError(f"The scope file {path} is not valid TOML.") from None
    try:
        return Scope.model_validate(data)
    except ValidationError as err:
        first = err.errors(include_input=False, include_url=False, include_context=False)[0]
        key = ".".join(str(part) for part in first["loc"]) or "(the whole file)"
        text = str(first["msg"]).removeprefix("Value error, ")
        raise ScopeError(f"The scope file {path} has a problem at {key}: {text}.") from None


def write_template(path: Path) -> Path:
    """Create a first scope file. An existing file is never changed."""
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as handle:
            handle.write(TEMPLATE)
    except FileExistsError:
        raise ScopeError(f"The scope file already exists: {path}. It was not changed.") from None
    except OSError:
        raise ScopeError(f"The scope file cannot be written: {path}.") from None
    return path


def describe(scope: Scope) -> str:
    """The scope in a few lines, for the terminal. A proof text is never shown."""
    lines = [f"Environment: {scope.environment}"]
    for target in scope.target:
        where = "this machine" if target.is_local else "another machine, a proof file is read before every run"
        addresses = f", must point to {', '.join(target.addresses)}" if _ip(target.host) is None and target.addresses else ""
        lines.append(f"  target {target.origin}{target.prefix}{addresses} ({where})")
    limits = scope.limits
    lines.append(f"  limits: {limits.requests_per_second:g} request(s) per second, {limits.max_requests} per run")
    lines.append(f"  deny list: {', '.join(scope.deny) if scope.deny else 'empty'}")
    return "\n".join(lines) + "\n"


TEMPLATE = '''\
# The scope file: the systems that the QA tool may send requests to.
#
# ONLY your own TEST systems, with fake data. Never production.
# This file is yours. It is not read from a commit, so a commit cannot add a host.

# A name for the test environment. A name that says "production" is refused.
environment = "test"

# Hosts that must never be touched, also when a target names them. "*" stands for any text.
# (Keep "environment" and "deny" above the first [[target]] line.)
deny = []
# deny = ["shop.example.org", "*.example.org"]

# One [[target]] for each base address that the tool may call.
[[target]]
# A test copy of your app on this machine:
base_url = "http://127.0.0.1:8000"

# A test copy on another machine (for example a VPS). Three more things are needed:
#   - https, when the machine is on the internet,
#   - addresses: the IP addresses that the name must point to. If the name
#     points to another address at run time, nothing is sent,
#   - proof: a long text of your own. Put it into a file on the target, at
#     /.well-known/qa-proof.txt . The tool reads that file before every run.
#     So only a system where you can put a file can be tested.
# [[target]]
# base_url = "https://test.example.org"
# addresses = ["203.0.113.7"]
# proof = "write-a-long-random-text-of-your-own-here"

[limits]
# The tool never sends more than this.
requests_per_second = 5
max_requests = 500
'''
