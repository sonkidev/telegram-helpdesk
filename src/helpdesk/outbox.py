"""Deliver committed notifications without holding a database transaction over network I/O."""

import asyncio
import logging
from typing import Protocol

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)

from .storage import Storage

log = logging.getLogger(__name__)


class Messenger(Protocol):
    async def send_message(self, chat_id: int, text: str) -> object: ...


async def deliver_one(storage: Storage, bot: Messenger) -> bool:
    """Claim one notification; retry transient errors, discard permanent ones.

    The lease is longer than the configured Telegram HTTP timeout. A process crash
    after Telegram accepts a send but before acknowledgement can still cause a
    duplicate. Telegram does not offer a client-side idempotency key for sends.
    """
    rows = await asyncio.to_thread(storage.lease_outbox, limit=1, lease_seconds=120)
    if not rows:
        return False
    row = rows[0]
    ident, lease = row["id"], row["lease_token"]
    attempts = row["attempts"]
    try:
        await asyncio.wait_for(bot.send_message(row["chat_id"], row["text"]), timeout=40)
    except (TelegramForbiddenError, TelegramBadRequest) as exc:
        log.warning("Notification %s permanently undeliverable: %s", ident, type(exc).__name__)
        await asyncio.to_thread(storage.fail_outbox, ident, lease, 0, permanent=True)
    except TelegramRetryAfter as exc:
        await asyncio.to_thread(storage.fail_outbox, ident, lease, max(1, exc.retry_after))
    except (TelegramAPIError, OSError, TimeoutError) as exc:
        # Bound the backoff; deliberately keep retrying transient failures.
        # Don't log exception text: transport errors can contain sensitive URLs.
        delay = min(3600, 2 ** min(attempts, 12))
        log.warning("Notification %s retry in %ss: %s", ident, delay, type(exc).__name__)
        await asyncio.to_thread(storage.fail_outbox, ident, lease, delay)
    else:
        await asyncio.to_thread(storage.ack_outbox, ident, lease)
    return True


async def run_outbox(storage: Storage, bot: Messenger) -> None:
    while True:
        try:
            if not await deliver_one(storage, bot):
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - long-running worker boundary
            # Keep the worker alive if a database or unexpected transport error occurs.
            log.error("Outbox worker encountered %s; retrying", type(exc).__name__)
            await asyncio.sleep(2)
