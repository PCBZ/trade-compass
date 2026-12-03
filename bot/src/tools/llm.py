"""LLM client via the Gemini API's OpenAI-compatible endpoint.

Model is selected dynamically from user preferences (set via /model in Telegram).
Available models are defined in bot/config.json.
Default model is whichever entry has "default": true in config.json.

The free tier is rate-limited per model, so one model can answer 429 while
another still has quota — hence `ainvoke_with_fallback`. Nothing is retried,
by this module or by the SDK underneath it: the cap is on requests, so a retry
competes with the next real call for the same budget.
"""

import logging
import os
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
        # The SDK retries 408, 409, 429 and 5xx twice of its own accord, which
        # put three HTTP requests behind every call this wrapper made. The free
        # tier caps requests per model per day, so those were spent against the
        # binding constraint — a 429 re-asked twice against a quota already
        # known to be gone. One ask per model, and the chain does the rest.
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


async def ainvoke_with_fallback(
    prompt: str,
    output_schema: Type[BaseModel],
    preferred: str | None = None,
) -> Any:
    """Invoke the preferred model, falling through the rest if it fails.

    One request per model, and no retry of any kind. The free tier caps
    requests per model per day, so a retry is a request spent against the same
    budget that is already the binding constraint — and the chain is itself the
    retry: a failure moves to a model whose quota is untouched.

    The SDK's own retries are disabled in get_llm for the same reason. Leaving
    them on put three requests behind every call here, which is most of why the
    daily quota ran out as early as it did.

    Raises the last error if every configured model fails.
    """
    models = _fallback_order(preferred)
    last: Exception | None = None

    for i, model in enumerate(models):
        try:
            result = await get_llm(model, output_schema).ainvoke(prompt)
            if i:
                log.warning("answered by fallback model %s", model)
            return result
        except Exception as exc:  # noqa: BLE001 — any failure is worth a fallback
            log.warning("model %s failed: %r", model, exc)
            last = exc

    raise last if last else RuntimeError("no LLM models configured")
