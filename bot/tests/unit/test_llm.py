"""Unit tests for the model fallback: its ordering and its failure handling.

`_fallback_order` is pure — it reads the committed config.json, no network. It
is load-bearing: free-tier quota is per model and 429s without warning, so the
order it returns is what keeps a rate-limited call from failing outright. The
loop in `ainvoke_with_fallback` is what acts on that order, so its error
handling is tested here against fake clients.
"""

from __future__ import annotations

import logging

import pytest

from src.config import get_default_model_id, get_model_ids
from src.tools import llm
from src.tools.llm import _fallback_order, ainvoke_with_fallback


def test_preferred_goes_first_and_nothing_is_dropped_or_duplicated():
    ids = get_model_ids()
    preferred = ids[-1]
    order = _fallback_order(preferred)
    assert order[0] == preferred
    assert set(order) == set(ids)
    assert len(order) == len(ids)  # the preferred model is not listed twice


def test_none_falls_back_to_the_default_first():
    order = _fallback_order(None)
    assert order[0] == get_default_model_id()
    assert set(order) == set(get_model_ids())


def test_unknown_preferred_is_dropped_and_the_default_goes_first(caplog):
    """A saved model from a former provider must not cost a failed call."""
    with caplog.at_level(logging.INFO):
        order = _fallback_order("nvidia/nemotron-3-super-120b-a12b:free")

    assert order == _fallback_order(None)
    assert order[0] == get_default_model_id()
    assert "nvidia/nemotron-3-super-120b-a12b:free" not in order
    assert "ignoring saved model nvidia/nemotron" in caplog.text


async def test_an_unknown_saved_model_is_never_called(scripted):
    await ainvoke_with_fallback(
        "p", object, preferred="nvidia/nemotron-3-super-120b-a12b:free"
    )
    assert scripted == [get_default_model_id()]


# ── ainvoke_with_fallback: failure handling ───────────────────────────────────
#
# get_llm is replaced with a fake client, so nothing touches the network. The
# fakes either answer or raise, which is all the fallback loop can see.


class _FakeClient:
    def __init__(self, outcome):
        self._outcome = outcome

    async def ainvoke(self, prompt):
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self._outcome


class _Script(list):
    """The models asked, in order. `outcomes` maps a model to what it raises."""

    def __init__(self) -> None:
        super().__init__()
        self.outcomes: dict[str, object] = {}


@pytest.fixture
def scripted(monkeypatch):
    """Make each model answer, or raise, as scripted. Returns the call log."""
    calls = _Script()

    def fake_get_llm(model, output_schema):
        calls.append(model)
        outcome = calls.outcomes.get(model, f"answer from {model}")
        if isinstance(outcome, list):
            # A list is consumed one call at a time, so a model can fail and
            # then answer — which is what a retried 5xx looks like.
            outcome = outcome.pop(0) if outcome else f"answer from {model}"
        return _FakeClient(outcome)

    monkeypatch.setattr(llm, "get_llm", fake_get_llm)
    return calls


async def test_the_preferred_model_answering_means_no_fallback(scripted, caplog):
    first = get_model_ids()[0]
    with caplog.at_level(logging.WARNING):
        result = await ainvoke_with_fallback("p", object, preferred=first)

    assert result == f"answer from {first}"
    assert scripted == [first]  # nothing else was tried
    assert "fallback" not in caplog.text


async def test_a_failing_model_falls_through_and_the_next_answer_is_returned(
    scripted, caplog
):
    first, second = get_model_ids()[:2]
    scripted.outcomes[first] = RuntimeError("429 quota exhausted")

    with caplog.at_level(logging.WARNING):
        result = await ainvoke_with_fallback("p", object, preferred=first)

    assert result == f"answer from {second}"
    assert scripted == [first, second]


async def test_a_fallback_answer_is_logged_with_the_model_that_gave_it(
    scripted, caplog
):
    first, second = get_model_ids()[:2]
    scripted.outcomes[first] = RuntimeError("boom")

    with caplog.at_level(logging.WARNING):
        await ainvoke_with_fallback("p", object, preferred=first)

    assert f"answered by fallback model {second}" in caplog.text
    assert f"model {first} failed" in caplog.text


async def test_every_model_failing_raises_the_last_error_after_trying_all(scripted):
    ids = get_model_ids()
    for i, m in enumerate(ids):
        scripted.outcomes[m] = RuntimeError(f"fail {i}")

    with pytest.raises(RuntimeError, match=f"fail {len(ids) - 1}"):
        await ainvoke_with_fallback("p", object, preferred=ids[0])

    assert scripted == ids


async def test_the_model_that_raised_last_decides_which_error_surfaces(scripted):
    ids = get_model_ids()
    scripted.outcomes[ids[0]] = ValueError("first")
    for m in ids[1:]:
        scripted.outcomes[m] = KeyError("last")

    with pytest.raises(KeyError):
        await ainvoke_with_fallback("p", object, preferred=ids[0])


# ── Transient 5xx vs quota ────────────────────────────────────────────────────
#
# The provider's 5xx is capacity and clears by itself; a 429 does not. Falling
# through on a 5xx spends another model's quota on a failure that would have
# cleared, so the two must not be handled the same way.


class _ProviderError(Exception):
    """A provider error shaped like the SDK's: status on the exception."""

    def __init__(self, status_code: int):
        super().__init__(f"Error code: {status_code} - upstream said so")
        self.status_code = status_code


@pytest.fixture
def instant(monkeypatch):
    """Drop the retry pause so the tests do not wait on it."""
    monkeypatch.setattr(llm, "_RETRY_DELAY", 0)


def test_the_sdk_does_not_retry_underneath_the_wrapper(monkeypatch):
    """The SDK retries 429 and 5xx twice by default, which put three requests
    behind every call and re-asked a quota already known to be gone.

    Builds a real client — no request is made, only its retry count read.
    """
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    assert llm.get_llm(get_model_ids()[0]).max_retries == 0


def test_a_status_on_the_exception_is_used():
    assert llm._status_of(_ProviderError(503)) == 503


def test_a_status_only_in_the_message_is_still_found():
    """A wrapped or re-raised error may carry the code in its text alone."""
    assert llm._status_of(RuntimeError("Error code: 503 - high demand")) == 503


def test_an_error_with_no_status_anywhere_reads_as_none():
    assert llm._status_of(RuntimeError("connection reset")) is None


async def test_a_transient_failure_retries_the_same_model(scripted, instant, caplog):
    first = get_model_ids()[0]
    scripted.outcomes[first] = [_ProviderError(503)]  # then it answers

    with caplog.at_level(logging.WARNING):
        result = await ainvoke_with_fallback("p", object, preferred=first)

    assert result == f"answer from {first}"
    assert scripted == [first, first]  # retried, never fell through
    assert "retrying it" in caplog.text
    assert "answered on retry" in caplog.text


async def test_a_transient_failure_that_persists_falls_through_after_one_retry(
    scripted, instant
):
    first, second = get_model_ids()[:2]
    scripted.outcomes[first] = _ProviderError(503)

    result = await ainvoke_with_fallback("p", object, preferred=first)

    assert result == f"answer from {second}"
    assert scripted == [first, first, second]  # one retry, then the next model


async def test_a_quota_failure_falls_through_without_retrying(scripted, instant):
    """429 means the quota is gone until it resets; asking again wastes a call."""
    first, second = get_model_ids()[:2]
    scripted.outcomes[first] = _ProviderError(429)

    result = await ainvoke_with_fallback("p", object, preferred=first)

    assert result == f"answer from {second}"
    assert scripted == [first, second]


async def test_a_retired_model_falls_through_without_retrying(scripted, instant):
    first, second = get_model_ids()[:2]
    scripted.outcomes[first] = _ProviderError(404)

    await ainvoke_with_fallback("p", object, preferred=first)

    assert scripted == [first, second]


async def test_every_model_running_hot_retries_each_once_then_raises(scripted, instant):
    ids = get_model_ids()
    for m in ids:
        scripted.outcomes[m] = _ProviderError(503)

    with pytest.raises(_ProviderError):
        await ainvoke_with_fallback("p", object, preferred=ids[0])

    assert scripted == [m for m in ids for _ in range(2)]


class _Dropped(Exception):
    """A transport failure, shaped like the SDK's: no HTTP status at all."""


_Dropped.__name__ = "APIConnectionError"


def test_a_transport_failure_counts_as_transient_though_it_has_no_status():
    exc = _Dropped("connection reset")
    assert llm._status_of(exc) is None
    assert llm._is_transient(exc)


def test_a_quota_failure_is_not_transient():
    assert not llm._is_transient(_ProviderError(429))


def test_a_plain_error_is_not_transient():
    assert not llm._is_transient(RuntimeError("something else"))


async def test_a_transport_failure_retries_the_same_model(scripted, instant):
    """It lost the SDK's retry when max_retries went to 0, so the wrapper owes
    it one."""
    first = get_model_ids()[0]
    scripted.outcomes[first] = [_Dropped("connection reset")]

    result = await ainvoke_with_fallback("p", object, preferred=first)

    assert result == f"answer from {first}"
    assert scripted == [first, first]
