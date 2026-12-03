"""Model calls that return validated JSON. Takes the client and model as arguments so it can be tested."""

from __future__ import annotations

import json
from typing import TypeVar

from pydantic import BaseModel, ValidationError

T = TypeVar("T", bound=BaseModel)

DEFAULT_MAX_TOKENS = 64000


class LLMError(RuntimeError):
    pass


def extract_json(text: str) -> str:
    """Pull the JSON object out of a model reply, tolerating code fences and surrounding prose."""
    text = text.strip()
    if text.startswith("```"):
        parts = text.split("```")
        text = parts[1] if len(parts) > 1 else text
        if text.lstrip().startswith("json"):
            text = text.lstrip()[len("json"):]
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise ValueError("no JSON object found in the model reply")
    return text[start:end + 1]


# Adaptive thinking with high effort: these stages need careful judgement, and Opus 5.5 defaults to medium effort.
REQUEST_OPTIONS = {"thinking": {"type": "adaptive"}, "output_config": {"effort": "high"}}


def _call(client, model: str, system: str, messages: list[dict], max_tokens: int):
    """Run one request. Streams when the client supports it (needed for large max_tokens)."""
    messages_api = client.messages
    if hasattr(messages_api, "stream"):
        with messages_api.stream(model=model, max_tokens=max_tokens, system=system, messages=messages,
                                 **REQUEST_OPTIONS) as stream:
            return stream.get_final_message()
    return messages_api.create(model=model, max_tokens=max_tokens, system=system, messages=messages,
                               **REQUEST_OPTIONS)


def _text_of(response) -> str:
    stop = getattr(response, "stop_reason", None)
    if stop == "refusal":
        raise LLMError("The model declined this request (stop_reason=refusal).")
    if stop == "max_tokens":
        raise LLMError("The model reply was cut off at max_tokens; try a smaller Feature or split the input.")
    return "".join(block.text for block in response.content if getattr(block, "type", "") == "text")


def complete_json(client, model: str, system: str, user: str, model_cls: type[T],
                  max_tokens: int = DEFAULT_MAX_TOKENS, retries: int = 1) -> T:
    """Ask for a JSON object matching model_cls. On a parse or validation failure, send the
    error back once so the model can correct its reply."""
    messages: list[dict] = [{"role": "user", "content": user}]
    last_error: Exception | None = None
    for _attempt in range(retries + 1):
        text = _text_of(_call(client, model, system, messages, max_tokens))
        try:
            return model_cls.model_validate(json.loads(extract_json(text)))
        except (ValueError, ValidationError) as exc:  # JSONDecodeError is a ValueError
            last_error = exc
            messages = messages + [
                {"role": "assistant", "content": text},
                {"role": "user", "content": (
                    f"Your reply was not valid: {str(exc)[:1500]}\n"
                    "Reply again with ONLY the corrected JSON object, no commentary and no code fences."
                )},
            ]
    raise LLMError(f"The model did not return valid JSON after {retries + 1} attempt(s): {str(last_error)[:500]}")
