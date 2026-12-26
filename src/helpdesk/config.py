"""Settings shared by the command line and the bot runtime."""

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True, slots=True)
class Settings:
    token: str = field(repr=False)
    staff_ids: frozenset[int]
    database: Path

    @classmethod
    def from_env(cls, *, require_token: bool = True) -> "Settings":
        load_dotenv()
        token = os.getenv("BOT_TOKEN", "").strip()
        raw_ids = os.getenv("STAFF_IDS", "")
        try:
            ids = frozenset(int(value.strip()) for value in raw_ids.split(",") if value.strip())
        except ValueError as exc:
            raise ValueError("STAFF_IDS must be comma-separated numeric Telegram user IDs") from exc
        if not ids or min(ids) <= 0:
            raise ValueError("Set STAFF_IDS to one or more positive Telegram user IDs")
        if require_token and not token:
            raise ValueError("Set BOT_TOKEN before starting the bot")
        database = Path(os.getenv("DATABASE_PATH", "data/helpdesk.sqlite3")).expanduser()
        if str(database) == "." or (database.exists() and database.is_dir()):
            raise ValueError("DATABASE_PATH must name a database file, not a directory")
        return cls(token, ids, database)
