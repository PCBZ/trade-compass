"""What the scheduled sends (/push, /report) need before they start.

FastAPI dependencies rather than middleware: only these two routes are for
Cloud Scheduler and send to a fixed chat. The Telegram webhook and /health must
stay open, and a missing chat ID must not break them.
"""

import logging
import os
from dataclasses import dataclass

import google.auth.transport.requests
from fastapi import Header, HTTPException
from google.auth import exceptions as google_auth_errors
from google.oauth2 import id_token
from telegram import Bot

log = logging.getLogger(__name__)

# Fetches Google's public keys to check token signatures. Module-level so the
# HTTP session is reused, and so tests can serve their own keys.
_transport = google.auth.transport.requests.Request()


def scheduler_only(authorization: str | None = Header(default=None)) -> None:
    """Accept the call only from Cloud Scheduler's own service account (#101).

    The service is public, because Telegram's webhook has to reach it, so
    Cloud Run checks nothing. Scheduler signs each call with a Google ID token;
    this checks its signature, expiry and issuer, that it was issued for this
    service (the audience), and that it belongs to the Scheduler account. The
    account is matched on its unique ID, which a deleted and recreated account
    with the same email does not get back.

    A plain function, so FastAPI runs it in a thread: the key fetch blocks.
    """
    audience = os.environ.get("SCHEDULER_AUDIENCE")
    caller_id = os.environ.get("SCHEDULER_CALLER_ID")
    if not audience or not caller_id:
        # Fail closed: without an audience google-auth would skip that check.
        log.error(
            "scheduled call refused: SCHEDULER_AUDIENCE or SCHEDULER_CALLER_ID not set"
        )
        raise HTTPException(
            status_code=500, detail="Scheduler caller check not configured"
        )

    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise _refuse(401, "no bearer token")

    try:
        claims = id_token.verify_oauth2_token(
            token.strip(), _transport, audience=audience
        )
    except google_auth_errors.TransportError:
        log.exception("scheduled call refused: could not fetch Google's keys")
        raise HTTPException(
            status_code=503, detail="Could not verify the caller"
        ) from None
    except (ValueError, google_auth_errors.GoogleAuthError) as e:
        # Bad signature, expired, wrong audience or issuer, or not a JWT.
        raise _refuse(401, f"invalid token: {str(e)[:200]}") from None

    if claims.get("sub") != caller_id:
        raise _refuse(
            403,
            f"token from another account: {claims.get('email') or claims.get('sub')}",
        )


def _refuse(status: int, reason: str) -> HTTPException:
    log.warning("scheduled call refused (%d): %s", status, reason)
    detail = "Not authenticated" if status == 401 else "Caller not allowed"
    return HTTPException(
        status_code=status, detail=detail, headers={"WWW-Authenticate": "Bearer"}
    )


@dataclass(frozen=True)
class Chat:
    """The bot and the chat a scheduled message goes to."""

    bot: Bot
    chat_id: str


def telegram_chat() -> Chat:
    """The configured chat, or a 500 naming the missing setting."""
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not chat_id:
        raise HTTPException(status_code=500, detail="TELEGRAM_CHAT_ID not set")
    # Imported here: building the application needs TELEGRAM_BOT_TOKEN, which
    # the bot already requires at startup, so there is no second check for it.
    from .bot import application

    return Chat(bot=application.bot, chat_id=chat_id)
