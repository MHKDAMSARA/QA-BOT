"""The gateway to the local model: the one door through which a prompt
leaves the tool.

Rules (PLAN.md, section 7 "LLM gateway", and section 9, rules 4, 7, 14):

* Only a model server on this machine. The address must be a loopback
  address, also after its name is looked up. There is no fallback to
  another address, no proxy is used, and a redirect is refused.
* The window (context size) is fixed and sent with every call. A prompt
  that does not fit is never sent in a cut form. Three things make sure:
  1. Before the call, the size is counted with a rule that counts too
     many tokens, not too few.
  2. The server is told to give an error and not to cut. Before the
     first real call, the gateway tests that the server does that.
  3. After the call, the token count that the server reports is checked.
  Why: without this, the server drops the START of a long prompt and
  gives no error. This was measured on the first target machine.
* Every call is written to a log, with the prompt and the answer. The
  same question with the same model, settings and prompt version is
  answered from that log. The log is as sensitive as the code.
* The model returns text only. Nothing it returns is run, and it has no
  tools.
"""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import os
import socket
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from qa.models import LlmConfig
from qa.safe_text import one_line

API_KEY_ENV = "QA_LLM_API_KEY"  # only needed for a server that asks for a key
# For the check before a call. Measured: about 3.9 characters per token
# for code. Counting 3 gives too many tokens, which is the safe side.
CHARS_PER_TOKEN = 3
OTHER_CHAR_TOKENS = 2  # a character outside ASCII can be several tokens
TEMPLATE_TOKENS = 64  # room for the tokens that the chat template adds
# For the check after a call: a real prompt never has more than about 8
# bytes per token. Fewer tokens than that means the server cut the prompt.
MAX_BYTES_PER_TOKEN = 8
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
KEEP_ALIVE = "10m"  # the model stays loaded this long, so the next question is faster
JSON_ATTEMPTS = 2
SEED = 1
_SHORT_TIMEOUT_S = 30.0  # for the small questions about the server itself
_FILE_MODE = 0o600
_BUSY_TIMEOUT_S = 30.0
_TOO_LONG_MARKS = ("exceeds the available context size", "longer than the context length")
# The text of the test "does the server refuse a long prompt?". It has
# this many characters for every token of the window: too long for sure.
_PROBE_LINE = "alpha beta gamma delta 12345\n"
_PROBE_CHARS_PER_TOKEN = 8
CUTS_PROMPTS = (
    "This model server cuts a prompt that is too long and gives no error. So it is not used. "
    'Update the model server, then use "qa model check".'
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    at             TEXT NOT NULL,
    cache_key      TEXT NOT NULL,
    purpose        TEXT NOT NULL,      -- for example "ask.summary"
    prompt_version TEXT NOT NULL,
    model          TEXT NOT NULL,
    model_digest   TEXT NOT NULL,
    params         TEXT NOT NULL,      -- JSON: window, longest answer, seed, answer form
    system_text    TEXT NOT NULL,
    user_text      TEXT NOT NULL,
    answer         TEXT NOT NULL DEFAULT '',
    prompt_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens  INTEGER NOT NULL DEFAULT 0,
    seconds        REAL NOT NULL DEFAULT 0,
    from_cache     INTEGER NOT NULL DEFAULT 0,
    cut            INTEGER NOT NULL DEFAULT 0,
    error          TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS calls_key ON calls(cache_key, id);
-- The log is append-only: an entry is never changed and never removed.
CREATE TRIGGER IF NOT EXISTS calls_no_update
BEFORE UPDATE ON calls
BEGIN
    SELECT RAISE(ABORT, 'the log of the model calls is append-only');
END;
CREATE TRIGGER IF NOT EXISTS calls_no_delete
BEFORE DELETE ON calls
BEGIN
    SELECT RAISE(ABORT, 'the log of the model calls is append-only');
END;
-- "INSERT OR REPLACE" with an existing id would overwrite a row without
-- firing the two triggers above.
CREATE TRIGGER IF NOT EXISTS calls_no_replace
BEFORE INSERT ON calls
WHEN EXISTS (SELECT 1 FROM calls WHERE id = NEW.id)
BEGIN
    SELECT RAISE(ABORT, 'the log of the model calls is append-only');
END;
-- Was the server tested: does it refuse a prompt that is too long?
CREATE TABLE IF NOT EXISTS server_checks (
    server_version TEXT NOT NULL,
    model_digest   TEXT NOT NULL,
    context_tokens INTEGER NOT NULL,
    refuses        INTEGER NOT NULL,
    at             TEXT NOT NULL,
    PRIMARY KEY (server_version, model_digest, context_tokens)
);
"""

Shape = TypeVar("Shape", bound=BaseModel)


class LlmError(Exception):
    """The model cannot be asked. The text is one simple sentence."""


class LlmNotReachable(LlmError):
    """The model server does not answer at all."""


class ModelInfo(BaseModel):
    name: str
    digest: str  # the ID of the model file in the server
    size_bytes: int = 0
    parameter_size: str = ""  # for example "7.6B"
    quantization: str = ""  # for example "Q4_K_M"
    native_context: int | None = None  # the longest window the model itself allows
    thinking: bool = False  # the model can write "thinking" text before its answer
    server_version: str = ""
    # True: the server does not answer, and this is what the log knows from
    # the last call. Then only answers that are in the log can be given.
    from_log: bool = False


@dataclass(frozen=True)
class LlmAnswer:
    text: str
    prompt_tokens: int = 0
    cached_prompt_tokens: int = 0  # how many of them the server had already read
    output_tokens: int = 0
    seconds: float = 0.0
    prompt_seconds: float = 0.0  # time to read the prompt
    output_seconds: float = 0.0  # time to write the answer
    from_cache: bool = False
    cut: bool = False  # the answer stopped at the longest allowed length


# --------------------------------------------------------------------------
# Address and size checks
# --------------------------------------------------------------------------


def local_base_url(base_url: str) -> str:
    """The checked address of the model server, with the looked-up number
    in place of a name. Raises LlmError unless it is on this machine."""
    try:
        parts = urllib.parse.urlsplit(base_url.strip())
        port = parts.port
    except ValueError:
        raise LlmError("The address of the model server in qa.toml is not a valid address.") from None
    host = parts.hostname
    # Only http: the traffic stays inside this machine, so https adds nothing.
    if parts.scheme != "http" or not host:
        raise LlmError("The address of the model server must start with http:// and name a host.")
    if parts.username or parts.password or parts.query or parts.fragment or parts.path not in ("", "/"):
        raise LlmError(
            "The address of the model server must be only a host and a port, for example http://127.0.0.1:11434."
        )
    port = port or 80
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        raise LlmError("The name of the model server cannot be looked up.") from None
    addresses = sorted({str(info[4][0]).split("%")[0] for info in found})
    try:
        all_local = bool(addresses) and all(ipaddress.ip_address(address).is_loopback for address in addresses)
    except ValueError:
        all_local = False
    if not all_local:
        raise LlmError(
            "The model server must run on this machine (an address such as 127.0.0.1). "
            "Another address is refused, because a prompt holds your code."
        )
    # The number is used from here on, so the name cannot point elsewhere later.
    address = addresses[0]
    return f"http://{f'[{address}]' if ':' in address else address}:{port}"


def estimate_tokens(text: str) -> int:
    """How many tokens a text has at most, roughly. Used before a call."""
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    other_chars = len(text) - ascii_chars
    return (ascii_chars + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN + other_chars * OTHER_CHAR_TOKENS


# --------------------------------------------------------------------------
# HTTP, without proxy and without redirects
# --------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None  # a redirect could lead to another machine: it becomes an error


def _request(url: str, body: dict[str, Any] | None, timeout: float, api_key: str | None) -> tuple[int, Any]:
    """One request to the model server. Returns (status, JSON or None)."""
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(url, data=data, headers=headers, method="GET" if data is None else "POST")
    # ProxyHandler({}): no proxy, also when the system or the environment names one.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            status = int(response.status)
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as err:
        status = int(err.code)
        try:
            raw = err.read(MAX_RESPONSE_BYTES + 1)
        except (OSError, http.client.HTTPException):
            raw = b""
    except TimeoutError:
        raise LlmError(f"The model server did not answer in {int(timeout)} seconds.") from None
    except (OSError, http.client.HTTPException) as err:  # OSError: also urllib.error.URLError
        if isinstance(getattr(err, "reason", None), TimeoutError):
            raise LlmError(f"The model server did not answer in {int(timeout)} seconds.") from None
        raise LlmNotReachable("The model server does not answer. Is it running on this machine?") from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise LlmError("The answer of the model server is too big.")
    try:
        return status, json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return status, None


# --------------------------------------------------------------------------
# The log, which is also the cache
# --------------------------------------------------------------------------


def _connect(path: Path) -> sqlite3.Connection:
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(os.open(path, os.O_RDWR | os.O_CREAT, _FILE_MODE))
        try:
            path.chmod(_FILE_MODE)
        except OSError:
            pass
        conn = sqlite3.connect(path, timeout=_BUSY_TIMEOUT_S)
        conn.row_factory = sqlite3.Row
        conn.executescript(_SCHEMA)
    except (OSError, sqlite3.Error):
        raise LlmError(f"The log of the model calls cannot be used: {path}") from None
    return conn


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cache_key(digest: str, prompt_version: str, params: dict[str, Any], system: str, user: str) -> str:
    text = json.dumps([digest, prompt_version, params, system, user], sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# The client
# --------------------------------------------------------------------------


class LlmClient:
    """Asks the one model of the config. Create it per command."""

    def __init__(self, config: LlmConfig, log_path: Path, api_key: str | None = None) -> None:
        if not config.model.strip():
            raise LlmError('No model is set. Set "model" in the [llm] part of qa.toml.')
        self._config = config
        self._base = local_base_url(config.base_url)
        self._log_path = log_path
        self._api_key = api_key if api_key is not None else (os.environ.get(API_KEY_ENV) or None)
        self._info: ModelInfo | None = None

    @property
    def config(self) -> LlmConfig:
        return self._config

    @property
    def base_url(self) -> str:
        """The checked address that is really used."""
        return self._base

    @property
    def log_path(self) -> Path:
        return self._log_path

    # -------------------------------------------------------------- model

    def info(self) -> ModelInfo:
        """What the server says about the model. Raises LlmError if the
        server does not answer, does not have the model, or the window
        of qa.toml is longer than the model allows."""
        if self._info is not None:
            return self._info
        wanted = self._config.model.strip()
        names = {wanted, wanted if ":" in wanted else f"{wanted}:latest"}
        try:
            status, data = _request(self._base + "/api/tags", None, _SHORT_TIMEOUT_S, self._api_key)
        except LlmNotReachable:
            # The server is off. An answer that is in the log can still be
            # given: for that, the model file of the last call is enough.
            known = self._last_known(names)
            if known is None:
                raise
            self._info = known
            return known
        models = data.get("models") if isinstance(data, dict) else None
        if status != 200 or not isinstance(models, list):
            raise LlmError(f"The model server gave no list of its models (status {status}).")
        for entry in models:
            if isinstance(entry, dict) and (entry.get("name") in names or entry.get("model") in names):
                info = self._model_info(entry)
                window = self._config.context_tokens
                if info.native_context is not None and window > info.native_context:
                    raise LlmError(
                        f"The window in qa.toml ({window} tokens) is longer than this model allows "
                        f"({info.native_context}). Set context_tokens to {info.native_context} or less."
                    )
                self._info = info
                return info
        known = ", ".join(one_line(str(entry.get("name", "")), 60) for entry in models if isinstance(entry, dict))
        raise LlmError(
            f'The model server does not have the model "{one_line(wanted, 80)}". It has: {known or "no model"}.'
        )

    def _last_known(self, names: set[str]) -> ModelInfo | None:
        """The model of the newest good call in the log, if it has one of these names."""
        marks = ", ".join("?" for _ in names)
        with closing(_connect(self._log_path)) as conn:
            row = conn.execute(
                f"SELECT model, model_digest FROM calls WHERE model IN ({marks}) AND error = ''"
                " ORDER BY id DESC LIMIT 1",
                sorted(names),
            ).fetchone()
        if row is None:
            return None
        return ModelInfo(name=row["model"], digest=row["model_digest"], from_log=True)

    def _model_info(self, entry: dict[str, Any]) -> ModelInfo:
        details = entry.get("details") if isinstance(entry.get("details"), dict) else {}
        digest = str(entry.get("digest") or "")
        if not digest:
            raise LlmError("The model server did not give the ID of the model file.")
        _status, version = _request(self._base + "/api/version", None, _SHORT_TIMEOUT_S, self._api_key)
        _status, show = _request(
            self._base + "/api/show", {"model": self._config.model.strip()}, _SHORT_TIMEOUT_S, self._api_key
        )
        show = show if isinstance(show, dict) else {}
        facts = show.get("model_info") if isinstance(show.get("model_info"), dict) else {}
        windows = [
            value
            for key, value in facts.items()
            if str(key).endswith(".context_length") and isinstance(value, int) and not isinstance(value, bool)
        ]
        abilities = show.get("capabilities") if isinstance(show.get("capabilities"), list) else []
        return ModelInfo(
            name=one_line(str(entry.get("name") or self._config.model), 120),
            digest=one_line(digest, 100),
            size_bytes=entry.get("size") if isinstance(entry.get("size"), int) else 0,
            parameter_size=one_line(str(details.get("parameter_size") or ""), 20),
            quantization=one_line(str(details.get("quantization_level") or ""), 20),
            native_context=windows[0] if windows and windows[0] > 0 else None,
            thinking="thinking" in abilities,
            server_version=one_line(str(version.get("version", "")), 30) if isinstance(version, dict) else "",
        )

    def _body(self, messages: list[dict[str, str]], limit: int, seed: int) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self._config.model.strip(),
            "messages": messages,
            "stream": False,
            "options": {
                "num_ctx": self._config.context_tokens,
                "num_predict": limit,
                "temperature": 0,
                "seed": seed,
            },
            # Never cut a prompt and never drop old text to make room: give an error.
            "truncate": False,
            "shift": False,
            "keep_alive": KEEP_ALIVE,
        }
        if self.info().thinking:
            # "Thinking" text would use up the short answer. It is turned off.
            body["think"] = False
        return body

    # ------------------------------------------------- the long-prompt test

    def refuses_long_prompt(self, *, again: bool = False) -> bool:
        """Does the server refuse a prompt that is longer than the window?

        The test sends such a prompt. A good server answers at once with
        an error. The result is remembered for this server version, model
        file and window. ``again`` runs the test also when a result is known.
        """
        info = self.info()
        window = self._config.context_tokens
        key = (info.server_version, info.digest, window)
        if not again:
            with closing(_connect(self._log_path)) as conn:
                known = conn.execute(
                    "SELECT refuses FROM server_checks"
                    " WHERE server_version = ? AND model_digest = ? AND context_tokens = ?",
                    key,
                ).fetchone()
            if known is not None:
                return bool(known["refuses"])
        text = _PROBE_LINE * (window * _PROBE_CHARS_PER_TOKEN // len(_PROBE_LINE) + 1)
        body = self._body([{"role": "user", "content": text}], 1, SEED)
        status, _data = _request(self._base + "/api/chat", body, float(self._config.timeout_s), self._api_key)
        if status not in (200, 400):
            raise LlmError(f"The model server answered the test with the long prompt with status {status}.")
        refuses = status == 400
        try:
            with closing(_connect(self._log_path)) as conn, conn:
                conn.execute("INSERT OR REPLACE INTO server_checks VALUES (?, ?, ?, ?, ?)", (*key, int(refuses), _now()))
        except sqlite3.Error:
            raise LlmError(f"The log of the model calls cannot be written: {self._log_path}") from None
        return refuses

    # ---------------------------------------------------------------- ask

    def ask(
        self,
        purpose: str,
        prompt_version: str,
        system: str,
        user: str,
        *,
        schema: dict[str, Any] | None = None,
        max_output_tokens: int | None = None,
        seed: int = SEED,
        use_cache: bool = True,
    ) -> LlmAnswer:
        """Send one prompt and return the text of the answer.

        ``purpose`` and ``prompt_version`` name the step, for the log. A
        changed prompt must get a new version, so an old answer is not
        reused for it. ``schema`` (a JSON schema) forces the form of the answer.
        """
        limit = max_output_tokens or self._config.max_output_tokens
        window = self._config.context_tokens
        needed = estimate_tokens(system) + estimate_tokens(user) + TEMPLATE_TOKENS + limit
        if needed > window:
            raise LlmError(
                f"The prompt is too long for the model: with the answer it needs about {needed} tokens, "
                f"and the window is {window}. It was not sent."
            )
        info = self.info()
        params = {"context_tokens": window, "max_output_tokens": limit, "seed": seed, "schema": schema}
        key = _cache_key(info.digest, prompt_version, params, system, user)
        row: dict[str, Any] = {
            "cache_key": key,
            "purpose": purpose,
            "prompt_version": prompt_version,
            "model": info.name,
            "model_digest": info.digest,
            "params": json.dumps(params, sort_keys=True),
            "system_text": system,
            "user_text": user,
        }
        if use_cache:
            cached = self._find(key)
            if cached is not None:
                self._store(row, cached, error="")
                return cached
        if not self.refuses_long_prompt():
            raise LlmError(CUTS_PROMPTS)
        body = self._body([{"role": "system", "content": system}, {"role": "user", "content": user}], limit, seed)
        if schema is not None:
            body["format"] = schema
        start = time.monotonic()
        try:
            status, data = _request(self._base + "/api/chat", body, float(self._config.timeout_s), self._api_key)
            answer = _read_answer(status, data, system, user, window, time.monotonic() - start)
        except LlmError as err:
            self._store(row, LlmAnswer(text="", seconds=time.monotonic() - start), error=str(err))
            raise
        self._store(row, answer, error="")
        return answer

    def ask_json(
        self,
        purpose: str,
        prompt_version: str,
        system: str,
        user: str,
        shape: type[Shape],
        *,
        schema: dict[str, Any] | None = None,
        max_output_tokens: int | None = None,
        use_cache: bool = True,
    ) -> tuple[Shape, LlmAnswer]:
        """Ask for an answer in the form of ``shape``. The answer is checked
        by code. A wrong form is asked again once, then it is an error.

        ``schema`` can give a narrower form than ``shape``, for example
        with a fixed list of allowed values.
        """
        form = schema if schema is not None else shape.model_json_schema()
        for attempt in range(JSON_ATTEMPTS):
            answer = self.ask(
                purpose,
                prompt_version,
                system,
                user,
                schema=form,
                max_output_tokens=max_output_tokens,
                seed=SEED + attempt,
                use_cache=use_cache,
            )
            try:
                return shape.model_validate_json(answer.text), answer
            except ValidationError:
                if answer.cut:
                    limit = max_output_tokens or self._config.max_output_tokens
                    raise LlmError(
                        f"The answer of the model was cut at {limit} tokens, so it is not complete. "
                        "Raise max_output_tokens in the [llm] part of qa.toml."
                    ) from None
        raise LlmError("The model did not answer in the form that was asked for, also on the second try.")

    # ---------------------------------------------------------------- log

    def _find(self, key: str) -> LlmAnswer | None:
        with closing(_connect(self._log_path)) as conn:
            found = conn.execute(
                "SELECT answer, prompt_tokens, output_tokens, cut FROM calls"
                " WHERE cache_key = ? AND error = '' AND from_cache = 0 ORDER BY id DESC LIMIT 1",
                (key,),
            ).fetchone()
        if found is None:
            return None
        return LlmAnswer(
            text=found["answer"],
            prompt_tokens=found["prompt_tokens"],
            output_tokens=found["output_tokens"],
            from_cache=True,
            cut=bool(found["cut"]),
        )

    def _store(self, row: dict[str, Any], answer: LlmAnswer, *, error: str) -> None:
        values = {
            **row,
            "at": _now(),
            "answer": answer.text,
            "prompt_tokens": answer.prompt_tokens,
            "output_tokens": answer.output_tokens,
            "seconds": round(answer.seconds, 3),
            "from_cache": int(answer.from_cache),
            "cut": int(answer.cut),
            "error": error,
        }
        names = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        try:
            with closing(_connect(self._log_path)) as conn, conn:
                conn.execute(f"INSERT INTO calls ({names}) VALUES ({marks})", list(values.values()))
        except sqlite3.Error:
            raise LlmError(f"The log of the model calls cannot be written: {self._log_path}") from None


def _number(data: dict[str, Any], key: str) -> int:
    value = data.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _read_answer(status: int, data: Any, system: str, user: str, window: int, seconds: float) -> LlmAnswer:
    """Check what the server sent back. Every doubt is an error: a wrong
    answer that looks right is worse than no answer."""
    if status != 200:
        text = one_line(str(data.get("error", "")), 200) if isinstance(data, dict) else ""
        if status == 400 and any(mark in text for mark in _TOO_LONG_MARKS):
            raise LlmError(
                f"The model server refused the prompt: it is longer than the window of {window} tokens. "
                "Nothing was cut and nothing was answered."
            )
        raise LlmError(f"The model server answered with an error (status {status}). {text}".strip())
    message = data.get("message") if isinstance(data, dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or data.get("done") is not True:
        raise LlmError("The model server gave an answer that this tool cannot read.")
    prompt_tokens = _number(data, "prompt_eval_count")
    size = len((system + user).encode("utf-8"))
    if prompt_tokens == 0 or prompt_tokens * MAX_BYTES_PER_TOKEN < size:
        raise LlmError(
            f"The model server read {prompt_tokens} tokens of a prompt of {size} bytes. "
            "It has probably cut the prompt, so the answer was thrown away."
        )
    return LlmAnswer(
        text=content,
        prompt_tokens=prompt_tokens,
        cached_prompt_tokens=_number(data, "prompt_eval_cached_count"),
        output_tokens=_number(data, "eval_count"),
        seconds=seconds,
        prompt_seconds=_number(data, "prompt_eval_duration") / 1e9,
        output_seconds=_number(data, "eval_duration") / 1e9,
        cut=data.get("done_reason") == "length",
    )
