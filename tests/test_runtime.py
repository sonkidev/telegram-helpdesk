import sqlite3

import pytest
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage

from helpdesk.cli import demo
from helpdesk.config import Settings
from helpdesk.outbox import deliver_one
from helpdesk.storage import Storage


class FakeMessenger:
    def __init__(self, error: Exception | None = None):
        self.error = error
        self.calls: list[tuple[int, str]] = []

    async def send_message(self, chat_id: int, text: str):
        self.calls.append((chat_id, text))
        if self.error:
            raise self.error


@pytest.fixture
def storage(tmp_path):
    store = Storage(tmp_path / "helpdesk.db", {20})
    store.initialize()
    return store


def outbox_row(storage):
    with sqlite3.connect(storage.path) as conn:
        conn.row_factory = sqlite3.Row
        return dict(conn.execute("SELECT * FROM outbox ORDER BY id LIMIT 1").fetchone())


@pytest.mark.asyncio
async def test_outbox_sends_and_acknowledges(storage):
    storage.create_ticket(10, "Sensitive subject", "Sensitive content", "create:1")
    messenger = FakeMessenger()
    assert await deliver_one(storage, messenger)
    assert len(messenger.calls) == 1
    recipient, text = messenger.calls[0]
    assert recipient == 20
    assert "Sensitive" not in text
    assert "/ticket 1" in text
    assert outbox_row(storage)["sent_at"] is not None
    assert not await deliver_one(storage, messenger)


@pytest.mark.asyncio
async def test_outbox_transient_error_reschedules(storage):
    storage.create_ticket(10, "Subject", "Body", "create:1")
    messenger = FakeMessenger(OSError("secret transport path"))
    assert await deliver_one(storage, messenger)
    row = outbox_row(storage)
    assert row["attempts"] == 1 and row["lease_token"] is None
    assert row["sent_at"] is None and row["failed_at"] is None
    assert not await deliver_one(storage, messenger)
    assert len(messenger.calls) == 1


@pytest.mark.asyncio
async def test_outbox_honors_flood_wait(storage):
    storage.create_ticket(10, "Subject", "Body", "create:1")
    before = outbox_row(storage)["available_at"]
    method = SendMessage(chat_id=20, text="test")
    messenger = FakeMessenger(TelegramRetryAfter(method, "retry", retry_after=42))
    assert await deliver_one(storage, messenger)
    assert outbox_row(storage)["available_at"] >= before + 42
    assert not await deliver_one(storage, messenger)


@pytest.mark.asyncio
async def test_outbox_marks_permanent_failures(storage):
    storage.create_ticket(10, "Subject", "Body", "create:1")
    method = SendMessage(chat_id=20, text="test")
    messenger = FakeMessenger(TelegramForbiddenError(method, "blocked"))
    assert await deliver_one(storage, messenger)
    assert outbox_row(storage)["failed_at"] is not None
    assert not await deliver_one(storage, messenger)


def test_config_validates_and_hides_token(monkeypatch, tmp_path):
    monkeypatch.setattr("helpdesk.config.load_dotenv", lambda: None)
    monkeypatch.setenv("BOT_TOKEN", "private-token-placeholder")
    monkeypatch.setenv("STAFF_IDS", "20, 21,20")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "bot.db"))
    settings = Settings.from_env()
    assert settings.staff_ids == {20, 21}
    assert "private-token-placeholder" not in repr(settings)
    monkeypatch.setenv("STAFF_IDS", "20,bad")
    with pytest.raises(ValueError, match="STAFF_IDS"):
        Settings.from_env()
    monkeypatch.setenv("STAFF_IDS", "20")
    monkeypatch.delenv("BOT_TOKEN")
    with pytest.raises(ValueError, match="BOT_TOKEN"):
        Settings.from_env()
    assert Settings.from_env(require_token=False).token == ""


def test_demo_is_offline(capsys):
    demo()
    result = capsys.readouterr().out
    assert "#1" in result
    assert "resolved" in result
    assert "no Telegram calls" in result
