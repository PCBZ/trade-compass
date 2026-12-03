"""Decision Agent — synthesises fundamental + sentiment via LLM.

Calls the Gemini LLM with structured output (with_structured_output).
Outputs a DecisionOutput written to state["decision"]. The verdict is delivered
to Telegram; each decision is also emitted as one structured JSON line, routed
to BigQuery, to accumulate the (prompt, response) corpus that eval reads. The
inputs are point-in-time and cannot be reconstructed later, hence capturing
them as they happen.
"""

import logging
from typing import Literal, Optional

from pydantic import BaseModel, Field

from ..state import AnalysisState
from ..tools.eval_log import log_decision
from ..tools.llm import ainvoke_with_fallback
from ..tools.prompt import build_decision_prompt

log = logging.getLogger(__name__)


# ── Structured output schema ──────────────────────────────────────────────────


class DecisionOutput(BaseModel):
    verdict: Literal["BUY", "HOLD", "SELL", "INSUFFICIENT_DATA"] = Field(
        description="Investment verdict"
    )
    confidence: Literal["low", "medium", "medium-high", "high"] = Field(
        description="Confidence level in the verdict"
    )
    thesis: str = Field(
        description="2-3 sentence investment thesis explaining the verdict"
    )
    key_assumptions: list[str] = Field(
        description="2-3 key assumptions this verdict depends on"
    )
    stop_loss: Optional[float] = Field(
        default=None, description="Suggested stop-loss price. Null if not applicable."
    )
    target_price: Optional[float] = Field(
        default=None, description="12-month price target. Null if insufficient data."
    )


def _position(ticker: str, holdings: list[dict]) -> dict | None:
    """The user's stake in `ticker`, or None when they do not hold it.

    Weight needs the whole portfolio, not just the matching row, which is why
    this takes the full list. `/decide` on an unheld ticker gets None and the
    prompt omits the section entirely.
    """
    held = next((h for h in holdings if h.get("symbol") == ticker), None)
    if not held:
        return None

    qty = held.get("qty") or 0
    market_value = held.get("market_value") or 0
    avg_cost = held.get("avg_cost") or 0
    total = sum(h.get("market_value") or 0 for h in holdings)

    price = market_value / qty if qty else None
    return {
        "qty": qty,
        "avg_cost": avg_cost or None,
        "market_value": market_value,
        "weight_pct": round(market_value / total * 100, 1) if total else None,
        "unrealized_pct": (
            round((price / avg_cost - 1) * 100, 1) if price and avg_cost else None
        ),
    }


# ── Agent ─────────────────────────────────────────────────────────────────────


async def decision_agent(state: AnalysisState) -> dict:
    """
    Builds a structured prompt from fundamental + sentiment analysis,
    calls the Gemini LLM with structured output.
    Writes: decision
    """
    ticker = state.get("ticker", "")
    raw = state.get("raw_data", {})
    fundamental = state.get("fundamental_analysis", {})
    sentiment = state.get("sentiment_analysis", {})
    preferences = state.get("preferences", {})
    holdings = state.get("holdings") or []

    # Defined up front so the failure path still logs something useful when it
    # is build_decision_prompt itself that raised.
    prompt = ""

    try:
        prompt = build_decision_prompt(
            ticker=ticker,
            profile=raw.get("profile", {}),
            fundamental=fundamental,
            sentiment=sentiment,
            preferences=preferences,
            position=_position(ticker, holdings),
        )

        # Model preference comes from /model in the bot; other configured models
        # stand in when a free pool is saturated.
        result: DecisionOutput = await ainvoke_with_fallback(
            prompt,
            output_schema=DecisionOutput,
            preferred=preferences.get("llm_model"),
        )

        decision = result.model_dump()

    except Exception as exc:
        # The repr of a provider error carries a JSON blob and a stack of
        # wrapper types. It used to be rendered straight into the Telegram
        # message as the thesis; the detail belongs in the logs, and the user
        # gets something they can act on.
        log.warning("%s: decision failed: %r", ticker, exc)
        decision = {
            "verdict": "INSUFFICIENT_DATA",
            "confidence": "low",
            "thesis": "Could not analyse this one right now — the model provider "
            "was unavailable. Try again in a few minutes.",
            "key_assumptions": [],
            "stop_loss": None,
            "target_price": None,
        }

    log_decision(ticker, prompt, decision)
    return {"decision": decision}
