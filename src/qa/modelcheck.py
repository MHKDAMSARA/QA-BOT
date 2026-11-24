"""qa model check: test the local model of a project and measure its speed.

It answers four questions:

1. Is the model server on this machine, and does it have the model?
2. Does the server refuse a prompt that is too long? (A server that cuts
   such a prompt without an error gives wrong answers that look right.)
3. Does the model answer in a form that was asked for?
4. How fast does it read and write on this machine?

One real question is sent to the model. It is a fixed test text, and it
holds nothing from your project.
"""

from __future__ import annotations

import time

from pydantic import BaseModel

from qa.llm import CUTS_PROMPTS, LlmClient, LlmError, ModelInfo

CHECK_VERSION = "model.check/1"
CHECK_OUTPUT_TOKENS = 80
SYSTEM_PROMPT_TOKENS = 400  # about the size of the fixed part of a real prompt
MIN_TOKENS_FOR_SPEED = 20  # with fewer tokens a speed says nothing
WORD = "ready"
NUMBER = 7

_SYSTEM = """\
This is a test of a model server.
Answer with JSON in this form:
{"word": "ready", "number": 7, "sentence": "A sentence."}
Use the word ready and the number 7. The sentence has about fifteen words and says what the code does.
"""
_CODE_LINE = "    total = total + price_of(item) * amount_of(item)  # add one line of the order\n"
_CODE_LINES = 15  # short enough for the smallest window that qa.toml allows


class _CheckShape(BaseModel):
    word: str = ""
    number: int = 0
    sentence: str = ""


class ModelCheck(BaseModel):
    base_url: str
    info: ModelInfo
    window: int
    refuses_long_prompt: bool
    form_ok: bool = False
    problem: str = ""  # why the test question could not be asked
    read_speed: float | None = None  # tokens per second
    write_speed: float | None = None
    full_prompt_seconds: float | None = None  # a question with as much evidence as qa.toml allows
    log_path: str = ""

    @property
    def ok(self) -> bool:
        return self.refuses_long_prompt and self.form_ok and not self.problem


def run_check(client: LlmClient) -> ModelCheck:
    """Test the model. Raises LlmError when the server or the model is not there."""
    info = client.info()
    config = client.config
    check = ModelCheck(
        base_url=client.base_url,
        info=info,
        window=config.context_tokens,
        refuses_long_prompt=client.refuses_long_prompt(again=True),
        log_path=str(client.log_path),
    )
    if not check.refuses_long_prompt:
        return check
    # The number at the start is new each time. So the server cannot use
    # text that it has read before, and the reading speed is a real one.
    system = f"Test number {time.time_ns()}.\n{_SYSTEM}"
    user = "def order_total(order):\n    total = 0\n" + _CODE_LINE * _CODE_LINES + "    return total\n"
    try:
        shape, answer = client.ask_json(
            "model.check",
            CHECK_VERSION,
            system,
            user,
            _CheckShape,
            max_output_tokens=CHECK_OUTPUT_TOKENS,
            use_cache=False,
        )
    except LlmError as err:
        return check.model_copy(update={"problem": str(err)})
    read_tokens = answer.prompt_tokens - answer.cached_prompt_tokens
    read_speed = write_speed = full = None
    if read_tokens >= MIN_TOKENS_FOR_SPEED and answer.prompt_seconds > 0:
        read_speed = read_tokens / answer.prompt_seconds
    if answer.output_tokens >= MIN_TOKENS_FOR_SPEED and answer.output_seconds > 0:
        write_speed = answer.output_tokens / answer.output_seconds
    if read_speed and write_speed:
        full = (config.prompt_tokens + SYSTEM_PROMPT_TOKENS) / read_speed + config.max_output_tokens / write_speed
    return check.model_copy(
        update={
            "form_ok": shape.word.strip().lower() == WORD and shape.number == NUMBER,
            "read_speed": read_speed,
            "write_speed": write_speed,
            "full_prompt_seconds": full,
        }
    )


def _size(size_bytes: int) -> str:
    return f"{size_bytes / 1e9:.1f} GB" if size_bytes > 0 else ""


def _speed(value: float | None) -> str:
    return f"{value:.1f} tokens per second" if value else "not measured"


def render_check(check: ModelCheck) -> str:
    """The result as plain text for the terminal."""
    info = check.info
    details = ", ".join(part for part in (info.parameter_size, info.quantization, _size(info.size_bytes)) if part)
    allows = f" (the model allows up to {info.native_context})" if info.native_context else ""
    lines = [
        "Model check",
        f"  server: {check.base_url}, on this machine" + (f", version {info.server_version}" if info.server_version else ""),
        f"  model: {info.name}" + (f" ({details})" if details else ""),
        f"  model file ID: {info.digest[:12]}",
        f"  window: {check.window} tokens{allows}",
    ]
    if check.refuses_long_prompt:
        lines.append("  OK     long prompt: the server refuses a prompt that is too long. It does not cut it.")
    else:
        lines.append(f"  FAILED long prompt: {CUTS_PROMPTS}")
    if check.problem:
        lines.append(f"  FAILED test question: {check.problem}")
    elif check.refuses_long_prompt and check.form_ok:
        lines.append("  OK     answer form: the model answered in the form that was asked for.")
    elif check.refuses_long_prompt:
        lines.append("  FAILED answer form: the model did not follow a very simple instruction.")
    if check.refuses_long_prompt and not check.problem:
        lines.append(f"  speed: it reads {_speed(check.read_speed)} and writes {_speed(check.write_speed)}")
        if check.full_prompt_seconds is not None:
            lines.append(
                f"  one question with a full prompt takes up to about {check.full_prompt_seconds:.0f} seconds. "
                "The first one takes longer: the model must be loaded."
            )
    lines.append(f"  log of all model calls: {check.log_path}")
    lines.append("")
    lines.append("Result: the model can be used." if check.ok else "Result: the model cannot be used like this.")
    return "\n".join(lines) + "\n"
