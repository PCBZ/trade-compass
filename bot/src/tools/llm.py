"""LLM client via the Gemini API's OpenAI-compatible endpoint.

Model is selected dynamically from user preferences (set via /model in Telegram).
Available models are defined in bot/config.json.
Default model is whichever entry has "default": true in config.json.

The free tier is rate-limited per model, so one model can answer 429 while
another still has quota — hence `ainvoke_with_fallback`. The same tier is also
preempted when the provider runs hot, which arrives as a 5xx and clears on its
own, so that case is retried rather than failed over.
"""

import asyncio
import logging
import os
import re
from typing import Any, Type

from langchain_openai import ChatOpenAI
from pydantic import BaseModel

from ..config import get_default_model_id, get_llm_base_url, get_model_ids

log = logging.getLogger(__name__)


def get_llm(
    model: str | None = None,
    output_schema: Type[BaseModel] | None = None,
) -> Any:
    """
    Returns a LangChain ChatOpenAI client pointed at the Gemini API.

    Model priority:
      1. model argument (from user preferences, set via /model in Telegram)
      2. default model defined in bot/config.json

    If output_schema is provided, returns llm.with_structured_output(schema)
    which guarantees the response is parsed into the given Pydantic model.

    Prefer ainvoke_with_fallback() for anything user-facing — it survives a
    rate-limited model, which this client alone does not.
    """
    model = model or get_default_model_id()

    llm = ChatOpenAI(
        model=model,
        openai_api_key=os.environ.get("GEMINI_API_KEY", ""),
        openai_api_base=get_llm_base_url(),
        temperature=0.2,  # low temperature for consistent financial analysis
        # The SDK retries 408, 409, 429 and 5xx twice of its own accord. That
        # put three HTTP requests behind every call this wrapper made — a 429
        # was re-asked twice against a quota already known to be gone, and the
        # "fall straight through" below never reached the wire. Retries belong
        # to ainvoke_with_fallback, which can tell the two cases apart.
        max_retries=0,
    )

    if output_schema is not None:
        return llm.with_structured_output(output_schema)

    return llm


def _fallback_order(preferred: str | None) -> list[str]:
    """Preferred model first, then every other configured one.

    A preferred model that is not configured is dropped, not tried: the saved
    preference can outlive the provider it was chosen for (an OpenRouter model
    survived the move to Gemini and 404'd on every call), so only the models in
    config.json are ever asked.
    """
    ids = get_model_ids()
    if preferred and preferred not in ids:
        log.warning("ignoring saved model %s: not configured", preferred)
        preferred = None
    preferred = preferred or get_default_model_id()
    return [preferred] + [m for m in ids if m != preferred]


# A 5xx is the provider's capacity, not our quota: the same model usually
# answers a moment later. 429 and 404 are different — an exhausted free-tier
# quota stays exhausted until it resets, and a retired model answers 404
# forever — so those fall straight through to the next model.
_TRANSIENT_STATUS = frozenset({500, 502, 503, 504})

# A dropped connection or a timeout carries no HTTP status and is every bit as
# transient as a 5xx. Matched by name, not by type: the SDK is a transitive
# dependency here, and the failure surfaces as either its error or httpx's.
_TRANSIENT_ERRORS = frozenset(
    {
        "APIConnectionError",
        "APITimeoutError",
        "ConnectError",
        "ConnectTimeout",
        "ReadTimeout",
        "RemoteProtocolError",
        "TimeoutException",
    }
)

# One retry per model. A portfolio sweep runs holdings sequentially inside a
# 300s request, so the retry budget has to stay well under that: three models
# at one retry each adds at most 3 x _RETRY_DELAY per holding.
_RETRY_DELAY = 2.0


def _status_of(exc: Exception) -> int | None:
    """The HTTP status behind a provider error, when it carries one.

    The SDK puts it on the exception; a wrapped or re-raised error may only
    have it in the message, hence the fallback to the text.
    """
    code = getattr(exc, "status_code", None)
    if isinstance(code, int):
        return code
    m = re.search(r"Error code: (\d{3})", str(exc))
    return int(m.group(1)) if m else None


def _is_transient(exc: Exception) -> bool:
    """Worth asking this model again, rather than spending another's quota."""
    if _status_of(exc) in _TRANSIENT_STATUS:
        return True
    return any(c.__name__ in _TRANSIENT_ERRORS for c in type(exc).__mro__)


async def ainvoke_with_fallback(
    prompt: str,
    output_schema: Type[BaseModel],
    preferred: str | None = None,
) -> Any:
    """Invoke the preferred model, falling through the rest if it fails.

    How a failure is handled depends on what it is. A 5xx is the provider
    running hot, so the same model is retried once after a short pause — the
    free tier is preempted under load and usually answers on the second ask.
    Anything else moves on: an exhausted quota stays exhausted until it resets,
    and a retired model answers 404 forever, so another model's quota is the
    thing likely to work right now.

    Falling through on a 5xx without retrying spends the other models' quota on
    a failure that would have cleared on its own, which is how one busy model
    used to take the whole chain down with it.

    Raises the last error if every configured model fails.
    """
    models = _fallback_order(preferred)
    last: Exception | None = None

    for i, model in enumerate(models):
        for attempt in range(2):
            try:
                result = await get_llm(model, output_schema).ainvoke(prompt)
                if attempt:
                    log.warning("model %s answered on retry", model)
                if i:
                    log.warning("answered by fallback model %s", model)
                return result
            except Exception as exc:  # noqa: BLE001 — any failure is worth a fallback
                last = exc
                if attempt == 0 and _is_transient(exc):
                    log.warning(
                        "model %s hit %s, retrying it in %.0fs",
                        model,
                        _status_of(exc) or type(exc).__name__,
                        _RETRY_DELAY,
                    )
                    await asyncio.sleep(_RETRY_DELAY)
                    continue
                log.warning("model %s failed: %r", model, exc)
                break

    raise last if last else RuntimeError("no LLM models configured")
