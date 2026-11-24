"""Tests for the gateway to the local model. A fake server is used: no real model."""

from __future__ import annotations

import json
import os
import socket
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from qa import llm
from qa.llm import LlmClient, LlmError, estimate_tokens, local_base_url
from qa.models import LlmConfig
from tests.fake_ollama import DIGEST, MODEL, FakeOllama

SYSTEM = "You are a test."
USER = "Say ok. " * 20


def _config(ollama: FakeOllama, **changes: Any) -> LlmConfig:
    values: dict[str, Any] = {"enabled": True, "base_url": ollama.base_url, "model": MODEL, "timeout_s": 20}
    values.update(changes)
    return LlmConfig(**values)


def _client(ollama: FakeOllama, tmp_path: Path, **changes: Any) -> LlmClient:
    return LlmClient(_config(ollama, **changes), tmp_path / "home" / "llm.sqlite")


def _rows(client: LlmClient) -> list[sqlite3.Row]:
    with closing(sqlite3.connect(client.log_path)) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute("SELECT * FROM calls ORDER BY id").fetchall()


def _error(client: LlmClient, **kwargs: Any) -> str:
    with pytest.raises(LlmError) as info:
        client.ask("test", "test/1", SYSTEM, USER, **kwargs)
    message = str(info.value)
    assert "\n" not in message and "Traceback" not in message
    return message


# ---- the address -----------------------------------------------------------


def test_only_an_address_on_this_machine_is_accepted() -> None:
    assert local_base_url("http://127.0.0.1:11434") == "http://127.0.0.1:11434"
    assert local_base_url(" http://127.0.0.1:11434/ ") == "http://127.0.0.1:11434"
    assert local_base_url("http://[::1]:8080") == "http://[::1]:8080"
    assert local_base_url("http://127.0.0.1") == "http://127.0.0.1:80"
    for address in ("http://192.168.1.20:11434", "http://8.8.8.8:11434", "http://0.0.0.0:11434", "http://[2001:db8::1]:80"):
        with pytest.raises(LlmError, match="must run on this machine"):
            local_base_url(address)


def test_a_name_is_looked_up_and_the_number_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    def lookup(answers: list[str]) -> None:
        found = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 11434)) for address in answers]
        monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: found)

    lookup(["127.0.0.1"])
    assert local_base_url("http://my-model-box:11434") == "http://127.0.0.1:11434"
    # One address of the name is on another machine: the name is refused.
    lookup(["127.0.0.1", "10.0.0.5"])
    with pytest.raises(LlmError, match="must run on this machine"):
        local_base_url("http://my-model-box:11434")
    lookup([])
    with pytest.raises(LlmError, match="must run on this machine"):
        local_base_url("http://my-model-box:11434")

    def no_such_name(*args: Any, **kwargs: Any) -> None:
        raise socket.gaierror("no such name")

    monkeypatch.setattr(socket, "getaddrinfo", no_such_name)
    with pytest.raises(LlmError, match="cannot be looked up"):
        local_base_url("http://my-model-box:11434")


@pytest.mark.parametrize(
    "address",
    [
        "https://127.0.0.1:11434",
        "ftp://127.0.0.1",
        "127.0.0.1:11434",
        "http://",
        "http://user:password@127.0.0.1:11434",
        "http://127.0.0.1:11434/v1",
        "http://127.0.0.1:11434/?x=1",
        "http://127.0.0.1:11434/#x",
        "http://127.0.0.1:99999",
        "http://127.0.0.1:port",
    ],
)
def test_an_address_with_more_than_host_and_port_is_refused(address: str) -> None:
    with pytest.raises(LlmError) as info:
        local_base_url(address)
    assert "password" not in str(info.value)


def test_the_client_needs_a_model_and_a_local_address(ollama: FakeOllama, tmp_path: Path) -> None:
    with pytest.raises(LlmError, match="No model is set"):
        _client(ollama, tmp_path, model="  ")
    with pytest.raises(LlmError, match="must run on this machine"):
        _client(ollama, tmp_path, base_url="http://10.1.2.3:11434")
    assert ollama.requests == []


# ---- token counting --------------------------------------------------------


def test_the_estimate_counts_too_many_tokens_not_too_few() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("abc") == 1 and estimate_tokens("abcd") == 2
    assert estimate_tokens("a" * 300) == 100
    # A character outside ASCII counts as two tokens.
    assert estimate_tokens("é") == 2 and estimate_tokens("ab é") == 1 + 2
    # Measured on a real model: about 3.9 characters per token for code.
    code = "    result = store.findings_for_run(run_id)  # sorted by proof level\n" * 10
    assert estimate_tokens(code) > len(code) / 3.9


# ---- one question ----------------------------------------------------------


def test_a_question_is_sent_with_a_fixed_window_and_without_cutting(ollama: FakeOllama, tmp_path: Path) -> None:
    ollama.answers = ["The answer."]
    client = _client(ollama, tmp_path, context_tokens=2048, max_output_tokens=100, prompt_tokens=300)
    answer = client.ask("test", "test/1", SYSTEM, USER)
    assert answer.text == "The answer." and not answer.from_cache and not answer.cut
    assert answer.prompt_tokens == len(SYSTEM + USER) // 4 and answer.output_tokens == 2
    assert answer.prompt_seconds == 2.0 and answer.output_seconds == 4.0

    (body,) = ollama.questions()
    assert body["model"] == MODEL and body["stream"] is False
    assert body["messages"] == [{"role": "system", "content": SYSTEM}, {"role": "user", "content": USER}]
    assert body["options"] == {"num_ctx": 2048, "num_predict": 100, "temperature": 0, "seed": 1}
    assert body["truncate"] is False and body["shift"] is False
    assert "format" not in body and "think" not in body and "tools" not in body


def test_every_call_is_in_the_log_with_prompt_and_answer(ollama: FakeOllama, tmp_path: Path) -> None:
    ollama.answers = ["The answer."]
    client = _client(ollama, tmp_path)
    client.ask("ask.summary", "ask.summary/1", SYSTEM, USER)
    (row,) = _rows(client)
    assert row["purpose"] == "ask.summary" and row["prompt_version"] == "ask.summary/1"
    assert row["model"] == MODEL and row["model_digest"] == DIGEST
    assert row["system_text"] == SYSTEM and row["user_text"] == USER and row["answer"] == "The answer."
    assert row["prompt_tokens"] > 0 and row["output_tokens"] > 0 and row["error"] == "" and row["from_cache"] == 0
    assert json.loads(row["params"])["context_tokens"] == 4096
    assert row["at"].endswith("Z")


def test_an_entry_of_the_log_cannot_be_changed_or_removed(ollama: FakeOllama, tmp_path: Path) -> None:
    client = _client(ollama, tmp_path)
    client.ask("test", "test/1", SYSTEM, USER)
    changes = [
        "UPDATE calls SET answer = 'something else'",
        "DELETE FROM calls",
        "INSERT OR REPLACE INTO calls (id, at, cache_key, purpose, prompt_version, model, model_digest, params,"
        " system_text, user_text) VALUES (1, 'x', 'x', 'x', 'x', 'x', 'x', 'x', 'x', 'x')",
    ]
    for change in changes:
        with closing(sqlite3.connect(client.log_path)) as conn, pytest.raises(sqlite3.DatabaseError, match="append-only"):
            conn.execute(change)
    (row,) = _rows(client)
    assert row["answer"] == "ok"
    # The log still works after these tries.
    assert client.ask("test", "test/1", SYSTEM, USER).from_cache and len(_rows(client)) == 2


@pytest.mark.skipif(os.name == "nt", reason="Windows has no file mode for the owner only")
def test_only_the_owner_can_read_the_log(ollama: FakeOllama, tmp_path: Path) -> None:
    client = _client(ollama, tmp_path)
    client.ask("test", "test/1", SYSTEM, USER)
    assert client.log_path.stat().st_mode & 0o777 == 0o600
    assert client.log_path.parent.stat().st_mode & 0o777 == 0o700


def test_a_schema_is_sent_as_the_form_of_the_answer(ollama: FakeOllama, tmp_path: Path) -> None:
    schema = {"type": "object", "properties": {"word": {"type": "string"}}, "required": ["word"]}
    _client(ollama, tmp_path).ask("test", "test/1", SYSTEM, USER, schema=schema)
    assert ollama.questions()[0]["format"] == schema


def test_thinking_is_turned_off_for_a_model_that_can_think(ollama: FakeOllama, tmp_path: Path) -> None:
    ollama.capabilities = ["completion", "thinking"]
    client = _client(ollama, tmp_path)
    assert client.info().thinking
    client.ask("test", "test/1", SYSTEM, USER)
    assert ollama.questions()[0]["think"] is False


# ---- the cache -------------------------------------------------------------


def test_the_same_question_is_answered_from_the_log(ollama: FakeOllama, tmp_path: Path) -> None:
    ollama.answers = ["first", "second"]
    first = _client(ollama, tmp_path).ask("test", "test/1", SYSTEM, USER)
    again = _client(ollama, tmp_path).ask("test", "test/1", SYSTEM, USER)  # a new command
    assert first.text == again.text == "first"
    assert again.from_cache and again.prompt_tokens == first.prompt_tokens
    assert len(ollama.questions()) == 1
    rows = _rows(_client(ollama, tmp_path))
    assert [row["from_cache"] for row in rows] == [0, 1]  # the cache hit is logged too

    fresh = _client(ollama, tmp_path).ask("test", "test/1", SYSTEM, USER, use_cache=False)
    assert fresh.text == "second" and not fresh.from_cache


def test_an_answer_in_the_log_is_given_also_when_the_server_is_off(ollama: FakeOllama, tmp_path: Path) -> None:
    ollama.answers = ["made last night"]
    _client(ollama, tmp_path).ask("test", "test/1", SYSTEM, USER)
    ollama.stop()  # the next morning the model server is not running
    client = _client(ollama, tmp_path)
    answer = client.ask("test", "test/1", SYSTEM, USER)
    assert answer.text == "made last night" and answer.from_cache and client.info().from_log
    # A question that is not in the log needs the server.
    assert _error(client, max_output_tokens=99) == "The model server does not answer. Is it running on this machine?"
    # A model that was never asked is not known from the log.
    assert "does not answer" in _error(_client(ollama, tmp_path, model="other-model"))


def test_a_change_of_prompt_version_model_or_settings_asks_again(ollama: FakeOllama, tmp_path: Path) -> None:
    def ask(client: LlmClient, version: str = "test/1", system: str = SYSTEM, user: str = USER, **kwargs: Any) -> None:
        client.ask("test", version, system, user, **kwargs)

    ask(_client(ollama, tmp_path))
    ask(_client(ollama, tmp_path))
    assert len(ollama.questions()) == 1
    ask(_client(ollama, tmp_path), version="test/2")
    ask(_client(ollama, tmp_path), system=SYSTEM + " More.")
    ask(_client(ollama, tmp_path), user=USER + " More.")
    ask(_client(ollama, tmp_path), schema={"type": "object"})
    ask(_client(ollama, tmp_path), max_output_tokens=99)
    ask(_client(ollama, tmp_path), seed=2)
    ask(_client(ollama, tmp_path, context_tokens=8192))
    assert len(ollama.questions()) == 8
    ollama.digest = "e" * 64  # the model file was replaced in the server
    ask(_client(ollama, tmp_path))
    assert len(ollama.questions()) == 9


def test_a_failed_call_is_logged_and_not_reused(ollama: FakeOllama, tmp_path: Path) -> None:
    ollama.chat_reply = (500, {"error": "the model crashed"})
    client = _client(ollama, tmp_path)
    assert "answered with an error (status 500). the model crashed" in _error(client)
    (row,) = _rows(client)
    assert row["error"] and row["answer"] == ""
    ollama.chat_reply = None
    assert client.ask("test", "test/1", SYSTEM, USER).text == "ok"
    assert len(ollama.questions()) == 2


# ---- a prompt that is too long ---------------------------------------------


def test_a_prompt_that_is_too_long_is_refused_before_anything_is_sent(ollama: FakeOllama, tmp_path: Path) -> None:
    client = _client(ollama, tmp_path, context_tokens=1024, prompt_tokens=200, max_output_tokens=100)
    with pytest.raises(LlmError) as info:
        client.ask("test", "test/1", SYSTEM, "word " * 1000)
    assert "too long for the model" in str(info.value) and "It was not sent." in str(info.value)
    assert ollama.requests == []
    # The room for the answer counts too.
    with pytest.raises(LlmError, match="too long for the model"):
        client.ask("test", "test/1", SYSTEM, "word " * 100, max_output_tokens=900)
    assert ollama.requests == []


def test_the_first_question_tests_that_the_server_refuses_a_long_prompt(ollama: FakeOllama, tmp_path: Path) -> None:
    client = _client(ollama, tmp_path, context_tokens=2048, prompt_tokens=300)
    client.ask("test", "test/1", SYSTEM, USER)
    (test,) = ollama.long_prompt_tests()
    assert test["truncate"] is False and test["options"]["num_ctx"] == 2048 and test["options"]["num_predict"] == 1
    assert len(test["messages"][0]["content"]) >= 2048 * 8
    # The result is remembered: the next question, also of a new command, does not test again.
    client.ask("test", "test/2", SYSTEM, USER)
    _client(ollama, tmp_path, context_tokens=2048, prompt_tokens=300).ask("test", "test/3", SYSTEM, USER)
    assert len(ollama.long_prompt_tests()) == 1 and len(ollama.questions()) == 3
    # A new server version, model file or window is tested again.
    ollama.version = "1.0.0"
    _client(ollama, tmp_path, context_tokens=2048, prompt_tokens=300).ask("test", "test/4", SYSTEM, USER)
    _client(ollama, tmp_path, context_tokens=4096).ask("test", "test/5", SYSTEM, USER)
    assert len(ollama.long_prompt_tests()) == 3


def test_a_server_that_cuts_a_long_prompt_is_never_asked(ollama: FakeOllama, tmp_path: Path) -> None:
    ollama.cuts_silently = True
    client = _client(ollama, tmp_path)
    assert _error(client) == llm.CUTS_PROMPTS
    assert ollama.questions() == [] and len(ollama.long_prompt_tests()) == 1
    assert _rows(client) == []  # no prompt was sent, so there is nothing to log
    # The bad result is remembered too.
    assert _error(_client(ollama, tmp_path)) == llm.CUTS_PROMPTS
    assert len(ollama.long_prompt_tests()) == 1
    # After a repair, "qa model check" tests again and the model can be used.
    ollama.cuts_silently = False
    repaired = _client(ollama, tmp_path)
    assert repaired.refuses_long_prompt(again=True)
    assert repaired.ask("test", "test/1", SYSTEM, USER).text == "ok"


def test_an_error_of_the_server_for_a_long_prompt_is_one_clear_sentence(ollama: FakeOllama, tmp_path: Path) -> None:
    from tests.fake_ollama import TOO_LONG

    client = _client(ollama, tmp_path)
    ollama.chat_reply = (400, {"error": TOO_LONG})
    message = _error(client)
    assert "refused the prompt" in message and "Nothing was cut" in message
    ollama.chat_reply = (400, {"error": "request (2700 tokens) exceeds the available context size (1024 tokens)"})
    assert "refused the prompt" in _error(client)


def test_an_answer_to_a_prompt_that_was_cut_is_thrown_away(ollama: FakeOllama, tmp_path: Path) -> None:
    """The second net: the server passed the test, but reports far too few tokens."""
    client = _client(ollama, tmp_path)
    user = "word " * 400  # 2000 bytes
    ollama.reported_prompt_tokens = 100
    with pytest.raises(LlmError, match="has probably cut the prompt"):
        client.ask("test", "test/1", SYSTEM, user)
    ollama.reported_prompt_tokens = None
    assert not client.ask("test", "test/1", SYSTEM, user).from_cache  # the bad answer was not kept
    ollama.chat_reply = (200, {"message": {"content": "x"}, "done": True})  # no token count at all
    with pytest.raises(LlmError, match="has probably cut the prompt"):
        client.ask("test", "test/2", SYSTEM, user)


# ---- problems with the server ----------------------------------------------


def test_a_server_that_is_not_running_gives_one_sentence(tmp_path: Path) -> None:
    with closing(socket.socket()) as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    config = LlmConfig(enabled=True, base_url=f"http://127.0.0.1:{port}", model=MODEL)
    client = LlmClient(config, tmp_path / "llm.sqlite")
    assert _error(client) == "The model server does not answer. Is it running on this machine?"


def test_a_slow_server_gives_a_timeout_sentence(ollama: FakeOllama, tmp_path: Path) -> None:
    client = _client(ollama, tmp_path, timeout_s=1)
    assert client.refuses_long_prompt()
    ollama.delay_s = 2.5
    assert _error(client) == "The model server did not answer in 1 seconds."


def test_a_model_that_the_server_does_not_have_is_named(ollama: FakeOllama, tmp_path: Path) -> None:
    client = _client(ollama, tmp_path, model="other-model")
    message = _error(client)
    assert 'does not have the model "other-model"' in message and f"It has: {MODEL}." in message
    assert ollama.questions() == []


def test_a_model_name_without_a_tag_means_latest(ollama: FakeOllama, tmp_path: Path) -> None:
    ollama.model = "tiny-model:latest"
    assert _client(ollama, tmp_path, model="tiny-model").info().name == "tiny-model:latest"


def test_what_the_server_says_about_the_model(ollama: FakeOllama, tmp_path: Path) -> None:
    info = _client(ollama, tmp_path).info()
    assert info.name == MODEL and info.digest == DIGEST and info.server_version == "0.99.0"
    assert info.native_context == 32768 and not info.thinking
    assert info.parameter_size == "1B" and info.quantization == "Q4_K_M" and info.size_bytes == 1_200_000_000


def test_a_window_longer_than_the_model_allows_is_refused(ollama: FakeOllama, tmp_path: Path) -> None:
    ollama.native_context = 2048
    message = _error(_client(ollama, tmp_path, context_tokens=4096))
    assert "longer than this model allows (2048)" in message
    assert ollama.questions() == [] and ollama.long_prompt_tests() == []
    # When the server does not say what the model allows, the window of qa.toml is used.
    ollama.native_context = None
    assert _client(ollama, tmp_path, context_tokens=4096).ask("test", "test/1", SYSTEM, USER).text == "ok"


@pytest.mark.parametrize(
    "reply",
    [
        (200, b"this is not JSON"),
        (200, {"message": {"content": "x"}, "done": False, "prompt_eval_count": 500}),
        (200, {"done": True, "prompt_eval_count": 500}),
        (200, {"message": {"content": 7}, "done": True, "prompt_eval_count": 500}),
        (200, ["a", "list"]),
    ],
)
def test_an_answer_that_cannot_be_read_is_an_error(ollama: FakeOllama, tmp_path: Path, reply: tuple[int, Any]) -> None:
    ollama.chat_reply = reply
    assert _error(_client(ollama, tmp_path)) == "The model server gave an answer that this tool cannot read."


def test_a_redirect_is_not_followed(ollama: FakeOllama, tmp_path: Path) -> None:
    other = FakeOllama().start()
    try:
        client = _client(ollama, tmp_path)
        assert client.refuses_long_prompt()
        ollama.redirect_to = other.base_url + "/api/chat"
        assert "status 302" in _error(client)
        assert other.requests == []
    finally:
        other.stop()


def test_a_proxy_of_the_environment_is_not_used(ollama: FakeOllama, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")  # nothing listens there
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    assert _client(ollama, tmp_path).ask("test", "test/1", SYSTEM, USER).text == "ok"


def test_the_api_key_is_sent_but_never_logged(ollama: FakeOllama, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key = "key-4f9a1c77e2b04d18"
    monkeypatch.setenv(llm.API_KEY_ENV, key)
    client = _client(ollama, tmp_path)
    client.ask("test", "test/1", SYSTEM, USER)
    assert all(headers.get("Authorization") == f"Bearer {key}" for _m, _p, _b, headers in ollama.requests)
    assert key.encode() not in client.log_path.read_bytes()

    monkeypatch.delenv(llm.API_KEY_ENV)
    ollama.requests.clear()
    _client(ollama, tmp_path).ask("test", "test/2", SYSTEM, USER)
    assert all("Authorization" not in headers for _m, _p, _b, headers in ollama.requests)


def test_a_log_that_cannot_be_used_is_one_sentence(ollama: FakeOllama, tmp_path: Path) -> None:
    folder = tmp_path / "is-a-folder.sqlite"
    folder.mkdir()
    client = LlmClient(_config(ollama), folder)
    assert "The log of the model calls cannot be used" in _error(client)
    assert ollama.questions() == []


# ---- answers in a fixed form -----------------------------------------------


class _Word(BaseModel):
    word: str
    number: int


def test_ask_json_checks_the_form_of_the_answer(ollama: FakeOllama, tmp_path: Path) -> None:
    ollama.answers = ['{"word": "ready", "number": 7}']
    shape, answer = _client(ollama, tmp_path).ask_json("test", "test/1", SYSTEM, USER, _Word)
    assert shape == _Word(word="ready", number=7) and answer.text
    assert ollama.questions()[0]["format"] == _Word.model_json_schema()


def test_ask_json_can_send_a_narrower_schema(ollama: FakeOllama, tmp_path: Path) -> None:
    narrow = {"type": "object", "properties": {"word": {"type": "string", "enum": ["a", "b"]}}}
    ollama.answers = ['{"word": "a", "number": 1}']
    _client(ollama, tmp_path).ask_json("test", "test/1", SYSTEM, USER, _Word, schema=narrow)
    assert ollama.questions()[0]["format"] == narrow


def test_a_wrong_form_is_asked_again_once_with_another_seed(ollama: FakeOllama, tmp_path: Path) -> None:
    ollama.answers = ['{"word": "ready"}', '{"word": "ready", "number": 7}']
    shape, _answer = _client(ollama, tmp_path).ask_json("test", "test/1", SYSTEM, USER, _Word)
    assert shape.number == 7
    assert [body["options"]["seed"] for body in ollama.questions()] == [1, 2]

    ollama.answers = ["not JSON", '{"number": "seven"}']
    with pytest.raises(LlmError, match="did not answer in the form"):
        _client(ollama, tmp_path).ask_json("test", "test/2", SYSTEM, USER, _Word)
    assert len(ollama.questions()) == 4


def test_an_answer_that_was_cut_is_not_asked_again(ollama: FakeOllama, tmp_path: Path) -> None:
    ollama.answers = ['{"word": "rea']
    ollama.done_reason = "length"
    with pytest.raises(LlmError) as info:
        _client(ollama, tmp_path, max_output_tokens=40).ask_json("test", "test/1", SYSTEM, USER, _Word)
    assert "was cut at 40 tokens" in str(info.value) and "max_output_tokens" in str(info.value)
    assert len(ollama.questions()) == 1


# ---- the config ------------------------------------------------------------


def test_the_evidence_and_the_answer_must_fit_the_window() -> None:
    assert LlmConfig().context_tokens == 4096
    LlmConfig(context_tokens=2450, prompt_tokens=1500, max_output_tokens=250)
    with pytest.raises(ValueError, match="context_tokens must be at least"):
        LlmConfig(context_tokens=2449, prompt_tokens=1500, max_output_tokens=250)
    with pytest.raises(ValueError):
        LlmConfig(context_tokens=512)
    with pytest.raises(ValueError):
        LlmConfig(backend="openai")
