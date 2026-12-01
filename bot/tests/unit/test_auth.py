"""Only Cloud Scheduler can start a push or the daily report (#101).

Tokens here are real signed JWTs. A key made for the test stands in for
Google's, and the key fetch is answered locally, so the signature, expiry,
audience and issuer checks all run for real, with no network.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from google.auth import crypt, jwt
from google.auth import exceptions as google_auth_errors

from src import auth
from src.tg import handlers, push
from src.tg import report as report_module
from src.tg.deps import Chat, telegram_chat

_AUDIENCE = "trade-compass-bot-scheduled"
_CALLER = "104242424242424242424"  # the Scheduler account's unique ID
_KID = "test-key"


def _key_pair():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    public = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode()
    return private, public


_GOOGLE_KEY, _GOOGLE_PUBLIC = _key_pair()
_OTHER_KEY, _ = _key_pair()


def _token(key: str = _GOOGLE_KEY, kid: str = _KID, **claims) -> str:
    now = int(time.time())
    payload = {
        "iss": "https://accounts.google.com",
        "aud": _AUDIENCE,
        "sub": _CALLER,
        "email": "trade-compass-scheduler@p.iam.gserviceaccount.com",
        "email_verified": True,
        "iat": now,
        "exp": now + 3600,
    }
    payload.update(claims)
    return jwt.encode(crypt.RSASigner.from_string(key, kid), payload).decode()


@pytest.fixture
def google(monkeypatch):
    """Answers the key fetch with the test key. Set `down` to fail it."""
    state = {"down": False, "fetches": 0}

    def fetch(url, method="GET", **_):
        state["fetches"] += 1
        if state["down"]:
            raise google_auth_errors.TransportError("connection refused")
        return SimpleNamespace(status=200, data=json.dumps({_KID: _GOOGLE_PUBLIC}).encode())

    monkeypatch.setattr(auth, "_transport", fetch)
    monkeypatch.setenv("SCHEDULER_AUDIENCE", _AUDIENCE)
    monkeypatch.setenv("SCHEDULER_CALLER_ID", _CALLER)
    return state


class _Graph:
    def __init__(self):
        self.runs = 0

    async def ainvoke(self, state):
        self.runs += 1
        return {}  # no holdings: the push returns before Telegram


class _Bot:
    def __init__(self):
        self.sent = []

    async def send_message(self, **kw):
        self.sent.append(kw)


@pytest.fixture
def bot_app(monkeypatch, google):
    """Both scheduled routes with the real caller check; records any work."""
    work = SimpleNamespace(graph=_Graph(), bot=_Bot(), reads=[], chats=0)

    async def prefs():
        return {"llm_model": ""}

    async def holdings():
        return []

    async def get_report(day):
        work.reads.append(day)
        return None

    def chat():
        work.chats += 1
        return Chat(bot=work.bot, chat_id="42")

    monkeypatch.setattr(handlers, "get_preferences", prefs)
    monkeypatch.setattr(handlers, "get_holdings", holdings)
    monkeypatch.setattr(push, "graph", work.graph)
    monkeypatch.setattr(report_module, "get_report", get_report)

    app = FastAPI()
    app.include_router(push.push_router)
    app.include_router(report_module.report_router)
    app.dependency_overrides[telegram_chat] = chat
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://bot")
    return client, work


_CALLS = {
    "push": ("/push", {"type": "noon"}),
    "report": ("/report", None),
}


async def _call(client, route, headers=None):
    path, body = _CALLS[route]
    async with client:
        return await client.post(path, json=body, headers=headers or {})


def _nothing_done(work):
    return (
        work.graph.runs == 0
        and work.reads == []
        and work.bot.sent == []
        and work.chats == 0
    )


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


# ── Refused ───────────────────────────────────────────────────────────────────

_NOW = int(time.time())

_BAD = {
    "no header": {},
    "not bearer": {"Authorization": f"Basic {_token()}"},
    "empty bearer": {"Authorization": "Bearer "},
    "not a token": _bearer("not-a-jwt"),
    "expired": _bearer(_token(iat=_NOW - 7200, exp=_NOW - 3600)),
    "another service": _bearer(_token(aud="https://someone-else.run.app")),
    "not google": _bearer(_token(iss="https://evil.example")),
    "signed by another key": _bearer(_token(key=_OTHER_KEY)),
    "unknown key id": _bearer(_token(kid="not-googles")),
}


@pytest.mark.parametrize("route", _CALLS)
@pytest.mark.parametrize("case", _BAD)
async def test_a_bad_token_is_refused_before_any_work(bot_app, route, case):
    client, work = bot_app
    r = await _call(client, route, _BAD[case])

    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    assert _nothing_done(work)


@pytest.mark.parametrize("route", _CALLS)
async def test_a_good_token_from_another_account_is_refused(bot_app, route):
    client, work = bot_app
    r = await _call(client, route, _bearer(_token(sub="999", email="someone@else.com")))

    assert r.status_code == 403
    assert _nothing_done(work)


@pytest.mark.parametrize("route", _CALLS)
@pytest.mark.parametrize("unset", ["SCHEDULER_AUDIENCE", "SCHEDULER_CALLER_ID"])
async def test_without_its_settings_the_check_refuses_everything(
    bot_app, monkeypatch, route, unset
):
    """Fails closed: with no audience, google-auth would skip that check."""
    monkeypatch.delenv(unset)
    client, work = bot_app
    r = await _call(client, route, _bearer(_token()))

    assert r.status_code == 500
    assert r.json()["detail"] == "Scheduler caller check not configured"
    assert _nothing_done(work)


@pytest.mark.parametrize("route", _CALLS)
async def test_if_googles_keys_cannot_be_fetched_nothing_runs(bot_app, google, route):
    google["down"] = True
    client, work = bot_app
    r = await _call(client, route, _bearer(_token()))

    assert r.status_code == 503
    assert _nothing_done(work)


async def test_no_header_is_refused_without_fetching_keys(bot_app, google):
    client, _ = bot_app
    await _call(client, "push")
    assert google["fetches"] == 0


# ── Accepted ──────────────────────────────────────────────────────────────────


async def test_a_signed_push_runs_as_before(bot_app):
    client, work = bot_app
    r = await _call(client, "push", _bearer(_token()))

    assert r.status_code == 200
    assert r.json() == {"sent": False, "reason": "no stock positions"}
    assert work.graph.runs == 1


async def test_a_signed_report_runs_as_before(bot_app):
    client, work = bot_app
    r = await _call(client, "report", _bearer(_token()))

    assert r.status_code == 200
    assert r.json()["sent"] is True
    assert len(work.reads) == 1
    [msg] = work.bot.sent
    assert msg["chat_id"] == "42"


# ── Left open ─────────────────────────────────────────────────────────────────


def test_only_the_scheduled_routes_check_the_caller(monkeypatch):
    """The webhook and the report page must stay reachable (/health lives in
    main.py, outside these routers)."""
    from fastapi.routing import APIRoute

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:test")  # building the bot needs one
    from src.tg.bot import webhook_router

    checked = {
        route.path
        for router in (webhook_router, push.push_router, report_module.report_router)
        for route in router.routes
        if isinstance(route, APIRoute)
        and any(d.dependency is auth.scheduler_only for d in route.dependencies)
    }
    assert checked == {"/push", "/report"}
