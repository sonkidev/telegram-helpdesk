"""Exercise real aiogram filters and routing with an in-process Telegram transport."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from itertools import count

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.methods import AnswerCallbackQuery, GetMe, SendMessage
from aiogram.types import Message, Update, User

from helpdesk.handlers import build_router
from helpdesk.storage import Storage

CUSTOMER = 101
OTHER = 102
STAFF = 201
STAFF2 = 202
NOW = 1_800_000_000


class FakeSession(BaseSession):
    """Record Bot API requests; no network sockets are ever opened."""

    def __init__(self) -> None:
        super().__init__()
        self.messages: list[SendMessage] = []
        self.answers: list[AnswerCallbackQuery] = []
        self._ids = count(10_000)

    async def close(self) -> None:
        pass

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, SendMessage):
            self.messages.append(method)
            return Message.model_validate(
                {
                    "message_id": next(self._ids),
                    "date": NOW,
                    "chat": {"id": method.chat_id, "type": "private"},
                    "from": {"id": bot.id, "is_bot": True, "first_name": "Helpdesk"},
                    "text": method.text,
                },
                context={"bot": bot},
            )
        if isinstance(method, AnswerCallbackQuery):
            self.answers.append(method)
            return True
        if isinstance(method, GetMe):
            return User(id=bot.id, first_name="Helpdesk", username="helpdesk_test_bot", is_bot=True)
        raise AssertionError(f"Unexpected Bot API request: {type(method).__name__}")

    async def stream_content(self, *args, **kwargs) -> AsyncGenerator[bytes, None]:
        raise AssertionError("Unexpected download")
        yield b""


class Harness:
    def __init__(self, storage: Storage) -> None:
        self.storage = storage
        self.session = FakeSession()
        self.bot = Bot("12345:fake-test-token", session=self.session)
        self.dispatcher = Dispatcher()
        self.dispatcher.include_router(build_router(storage))
        self.ids = count(1)

    async def message(
        self, actor: int, text: str, *, message_id: int | None = None, group: bool = False
    ) -> None:
        update = Update.model_validate(
            {
                "update_id": next(self.ids),
                "message": {
                    "message_id": message_id if message_id is not None else next(self.ids),
                    "date": NOW,
                    "chat": {
                        "id": -1001 if group else actor,
                        "type": "group" if group else "private",
                    },
                    "from": {"id": actor, "is_bot": False, "first_name": "Tester"},
                    "text": text,
                },
            },
            context={"bot": self.bot},
        )
        await self.dispatcher.feed_update(self.bot, update)

    async def callback(
        self, actor: int, data: str, *, event_id: str | None = None, chat_id: int | None = None
    ) -> None:
        query_id = event_id or str(next(self.ids))
        update = Update.model_validate(
            {
                "update_id": next(self.ids),
                "callback_query": {
                    "id": query_id,
                    "from": {"id": actor, "is_bot": False, "first_name": "Tester"},
                    "chat_instance": "fake",
                    "data": data,
                    "message": {
                        "message_id": next(self.ids),
                        "date": NOW,
                        "chat": {"id": chat_id or actor, "type": "private"},
                        "from": {"id": self.bot.id, "is_bot": True, "first_name": "Helpdesk"},
                        "text": "Keyboard",
                    },
                },
            },
            context={"bot": self.bot},
        )
        await self.dispatcher.feed_update(self.bot, update)

    def last(self) -> SendMessage:
        return self.session.messages[-1]

    def buttons(self) -> list[str]:
        return [
            button.callback_data
            for row in self.last().reply_markup.inline_keyboard
            for button in row
        ]


@pytest.fixture
async def harness(tmp_path):
    db = Storage(tmp_path / "ui.sqlite3", {STAFF, STAFF2})
    db.initialize()
    harness = Harness(db)
    yield harness
    await harness.bot.session.close()


async def test_start_and_public_chat_filter(harness):
    await harness.message(CUSTOMER, "/start")
    assert "hd:tickets:0" in harness.buttons()
    assert "hd:queue:0" not in harness.buttons()
    await harness.message(STAFF, "/start")
    assert "hd:queue:0" in harness.buttons()
    before = len(harness.session.messages)
    await harness.message(CUSTOMER, "/new Secret | Sensitive", group=True)
    assert len(harness.session.messages) == before
    assert harness.storage.list_tickets(CUSTOMER) == []


async def test_creation_and_duplicate_events(harness):
    await harness.message(CUSTOMER, "/new <b>Issue</b> | <script>literal</script>", message_id=50)
    for _ in range(2):
        await harness.message(
            CUSTOMER, "/new <b>Issue</b> | <script>literal</script>", message_id=50
        )
    assert len(harness.storage.list_tickets(CUSTOMER)) == 1
    ident = harness.storage.list_tickets(CUSTOMER)[0]["id"]
    await harness.callback(CUSTOMER, f"hd:ticket:{ident}")
    assert "<b>Issue</b>" in harness.last().text
    assert "<script>literal</script>" in harness.last().text
    assert harness.last().parse_mode is None
    await harness.message(CUSTOMER, f"/reply {ident} More details", message_id=51)
    await harness.message(CUSTOMER, f"/reply {ident} More details", message_id=51)
    history = harness.storage.get_ticket(CUSTOMER, ident)["history"]
    assert len(history) == 2
    assert history[-1]["body"] == "More details"


async def test_complete_workflow(harness):
    await harness.message(CUSTOMER, "/new Доступ | Не получается войти")
    ident = harness.storage.list_tickets(CUSTOMER)[0]["id"]
    await harness.callback(STAFF, "hd:queue:0")
    assert f"hd:ticket:{ident}" in harness.buttons()
    await harness.callback(STAFF, f"hd:ticket:{ident}")
    assert f"hd:claim:{ident}" in harness.buttons()
    await harness.callback(STAFF, f"hd:claim:{ident}", event_id="claim-1")
    await harness.callback(STAFF, f"hd:claim:{ident}", event_id="claim-1")
    assert harness.storage.get_ticket(CUSTOMER, ident)["assignee"] == STAFF
    await harness.message(STAFF, f"/reply {ident} Попробуйте ещё раз")
    await harness.callback(STAFF, f"hd:resolve:{ident}")
    assert harness.storage.get_ticket(CUSTOMER, ident)["status"] == "resolved"
    await harness.callback(CUSTOMER, f"hd:ticket:{ident}")
    assert f"hd:reopen:{ident}" in harness.buttons()
    assert f"hd:audit:{ident}:0" not in harness.buttons()
    await harness.callback(CUSTOMER, f"hd:reopen:{ident}")
    ticket = harness.storage.get_ticket(CUSTOMER, ident)
    assert (ticket["assignee"], ticket["status"]) == (None, "open")
    await harness.message(STAFF2, f"/claim {ident}")
    assert harness.storage.get_ticket(CUSTOMER, ident)["assignee"] == STAFF2
    await harness.message(CUSTOMER, f"/close {ident}")
    assert harness.storage.get_ticket(CUSTOMER, ident)["status"] == "closed"
    await harness.message(STAFF2, f"/audit {ident}")
    assert "Журнал событий" in harness.last().text


async def test_unauthorized_and_stale_callback(harness):
    await harness.message(CUSTOMER, "/new Private | Sensitive support question")
    ident = harness.storage.list_tickets(CUSTOMER)[0]["id"]
    await harness.callback(OTHER, f"hd:ticket:{ident}")
    assert harness.session.answers[-1].show_alert
    assert "Sensitive support question" not in harness.session.answers[-1].text
    await harness.callback(OTHER, f"hd:claim:{ident}")
    assert harness.storage.get_ticket(CUSTOMER, ident)["assignee"] is None
    await harness.callback(OTHER, "hd:queue:0")
    assert harness.session.answers[-1].show_alert
    await harness.callback(CUSTOMER, f"hd:audit:{ident}:0")
    assert harness.session.answers[-1].show_alert
    # Even a callback payload delivered in another private chat cannot mutate the ticket.
    await harness.callback(STAFF, f"hd:claim:{ident}", chat_id=OTHER)
    assert harness.storage.get_ticket(CUSTOMER, ident)["assignee"] is None
    await harness.callback(STAFF, f"hd:claim:{ident}")
    await harness.callback(STAFF2, f"hd:claim:{ident}")
    assert harness.storage.get_ticket(CUSTOMER, ident)["assignee"] == STAFF


async def test_history_preserves_long_messages_and_paginates(harness):
    body = "🙂" * 3000
    await harness.message(CUSTOMER, f"/new Issue | {body}")
    ident = harness.storage.list_tickets(CUSTOMER)[0]["id"]
    await harness.message(CUSTOMER, f"/reply {ident} Latest")
    await harness.callback(CUSTOMER, f"hd:history:{ident}:0")
    assert "Latest" in harness.last().text
    assert f"hd:history:{ident}:1" in harness.buttons()
    before = len(harness.session.messages)
    await harness.callback(CUSTOMER, f"hd:history:{ident}:1")
    emitted = harness.session.messages[before:]
    assert "".join(message.text for message in emitted).count("🙂") == 3000
    assert all(len(message.text.encode("utf-16-le")) // 2 <= 4096 for message in emitted)
    assert f"hd:history:{ident}:0" in harness.buttons()


async def test_invalid_command_and_callback(harness):
    await harness.message(CUSTOMER, "/new missing separator")
    assert "Формат:" in harness.last().text
    await harness.message(CUSTOMER, "/ticket 9999999999999999999999999")
    assert "Проверьте" in harness.last().text
    await harness.callback(CUSTOMER, "hd:claim:not-an-id")
    assert harness.session.answers[-1].show_alert
    assert harness.storage.list_tickets(CUSTOMER) == []
