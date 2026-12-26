"""Command line entry point. `demo` is offline, `run` uses Telegram polling."""

import argparse
import asyncio
import contextlib
import logging
import tempfile
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession

from .config import Settings
from .handlers import build_router
from .outbox import run_outbox
from .storage import Storage


def prepare(settings: Settings) -> Storage:
    settings.database.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    storage = Storage(settings.database, set(settings.staff_ids))
    storage.initialize()
    # Tickets can include personal data. Restrict the DB's mode on Unix.
    settings.database.chmod(0o600)
    return storage


async def run_bot(settings: Settings, storage: Storage) -> None:
    bot = Bot(settings.token, session=AiohttpSession(timeout=30))
    dp = Dispatcher()
    dp.include_router(build_router(storage))
    worker = asyncio.create_task(run_outbox(storage, bot), name="telegram-outbox")
    try:
        await dp.start_polling(
            bot,
            allowed_updates=dp.resolve_used_update_types(),
            handle_as_tasks=False,
            close_bot_session=False,
        )
    finally:
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker
        await bot.session.close()


def demo() -> None:
    """A completely local example using fictional accounts and a disposable database."""
    with tempfile.TemporaryDirectory(prefix="helpdesk-demo-") as directory:
        db = Storage(Path(directory) / "demo.sqlite3", {900001})
        db.initialize()
        ticket = db.create_ticket(
            100001, "Unable to sign in", "My password reset link expired.", "demo:1"
        )
        db.claim(900001, ticket, "demo:2")
        db.reply(900001, ticket, "Please request a fresh link, then try again.", "demo:3")
        db.reply(100001, ticket, "It works now, thanks!", "demo:4")
        db.change_status(900001, ticket, "resolved", "demo:5")
        view = db.get_ticket(100001, ticket)
        print(f"#{view['id']} · {view['subject']} · {view['status']}")
        for entry in view["history"]:
            print(f"  {entry['role']}: {entry['body']}")
        print("Demo complete. Temporary database discarded; no Telegram calls made.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="helpdesk", description="Transactional Telegram Helpdesk")
    parser.add_argument("command", choices=("init", "demo", "run"))
    args = parser.parse_args(argv)
    # Ensure newly created SQLite, WAL/SHM files and directories aren't world-readable.
    import os

    os.umask(0o077)
    if args.command == "demo":
        demo()
        return 0
    try:
        settings = Settings.from_env(require_token=args.command == "run")
        storage = prepare(settings)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    if args.command == "init":
        print(f"Database initialized: {settings.database}")
        return 0
    logging.basicConfig(
        level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    asyncio.run(run_bot(settings, storage))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
