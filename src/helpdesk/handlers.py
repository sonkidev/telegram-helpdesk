"""Stateless, private-chat Telegram interface for the ticket service."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from typing import Any, TypeVar

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)

from .storage import AccessDenied, InvalidAction, NotFound, Storage

T = TypeVar("T")
PAGE = 8
HISTORY_PAGE = 1
STATUSES = {
    "open": "🟡 Открыта",
    "in_progress": "🔵 В работе",
    "resolved": "🟢 Решена",
    "closed": "⚪ Закрыта",
}
ERRORS = (AccessDenied, InvalidAction, NotFound, ValueError)


def _error(exc: Exception) -> str:
    # Do not echo database errors, user identifiers or permission details.
    if isinstance(exc, (AccessDenied, NotFound)):
        return "Эта заявка вам недоступна."
    if isinstance(exc, InvalidAction):
        return "Это действие больше недоступно. Обновите заявку и попробуйте снова."
    return "Проверьте формат команды и длину текста."


def _role(role: str) -> str:
    return {"customer": "Клиент", "staff": "Оператор"}.get(role, role)


def _action(action: str) -> str:
    if action.startswith("status:") and "->" in action:
        before, after = action.removeprefix("status:").split("->", 1)
        return f"Статус: {_label(before)} → {_label(after)}"
    return {
        "created": "Создание заявки",
        "claimed": "Заявка принята",
        "replied": "Ответ",
    }.get(action, action)


def _label(status: str) -> str:
    return STATUSES.get(status, status)


def _button(text: str, action: str, *args: int) -> InlineKeyboardButton:
    payload = ":".join(["hd", action, *(str(arg) for arg in args)])
    return InlineKeyboardButton(text=text, callback_data=payload)


def _kb(rows: Sequence[Sequence[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[list(row) for row in rows])


def _menu(staff: bool) -> InlineKeyboardMarkup:
    rows = [
        [_button("＋ Новая заявка", "newhelp"), _button("🎫 Мои заявки", "tickets", 0)],
    ]
    if staff:
        rows.append([_button("🛟 Очередь поддержки", "queue", 0)])
    rows.append([_button("❔ Помощь", "help")])
    return _kb(rows)


def _help(staff: bool) -> str:
    guide = (
        "👋 Добро пожаловать в Helpdesk\n\n"
        "Здесь можно обратиться в поддержку, следить за статусом заявки и отвечать оператору. "
        "Не отправляйте пароли, платёжные реквизиты и другие секреты.\n\n"
        "/new Тема | Вопрос — создать заявку\n"
        "/tickets — ваши заявки\n"
        "/ticket 12 — посмотреть заявку\n"
        "/history 12 — история переписки\n"
        "/reply 12 Сообщение — ответить\n"
        "/close 12 — закрыть заявку\n"
        "/reopen 12 — вернуть заявку в очередь\n"
        "/help — показать инструкцию"
    )
    if staff:
        guide += (
            "\n\n🛟 Оператор\n"
            "/queue — очередь поддержки\n"
            "/claim 12 — принять открытую заявку\n"
            "/resolve 12 — отметить принятую заявку решённой\n"
            "/audit 12 — журнал событий заявки"
        )
    return guide


def _positive_id(value: str | None) -> int:
    if not value:
        raise ValueError("missing id")
    raw = value.strip().removeprefix("#")
    if not raw.isascii() or not raw.isdigit() or len(raw) > 18:
        raise ValueError("invalid id")
    result = int(raw)
    if result <= 0:
        raise ValueError("invalid id")
    return result


def _page(value: str) -> int:
    if not value.isascii() or not value.isdigit() or len(value) > 8:
        raise ValueError("invalid page")
    return int(value)


def _event(message: Message) -> str:
    return f"message:{message.chat.id}:{message.message_id}"


def _callback_event(query: CallbackQuery) -> str:
    return f"callback:{query.id}"


def _identity(message: Message) -> int:
    if message.from_user is None or message.chat.id != message.from_user.id:
        raise ValueError("invalid private actor")
    return message.from_user.id


def _clip(value: Any, length: int) -> str:
    text = str(value)
    return text if len(text) <= length else text[: length - 1] + "…"


def _paging(
    action: str, args: tuple[int, ...], page: int, count: int, size: int
) -> list[InlineKeyboardButton]:
    row = []
    if page > 0:
        row.append(_button("‹ Назад", action, *args, page - 1))
    if (page + 1) * size < count:
        row.append(_button("Далее ›", action, *args, page + 1))
    return row


def _list_view(
    tickets: list[dict[str, Any]], page: int, queue: bool, staff: bool
) -> tuple[str, InlineKeyboardMarkup]:
    count = len(tickets)
    page = min(page, max(0, (count - 1) // PAGE))
    title = "🛟 Очередь поддержки" if queue else "🎫 Мои заявки"
    if not tickets:
        return title + "\n\nЗдесь пока нет заявок.", _menu(staff)
    lines = [title, f"Заявок: {count} · страница {page + 1}/{(count + PAGE - 1) // PAGE}", ""]
    rows = []
    for ticket in tickets[page * PAGE : (page + 1) * PAGE]:
        ident = ticket["id"]
        subject = _clip(ticket["subject"], 50).replace("\n", " ")
        lines.append(f"#{ident} · {_label(ticket['status'])}\n{subject}")
        rows.append([_button(f"#{ident} · {subject}", "ticket", ident)])
    pager = _paging("queue" if queue else "tickets", (), page, count, PAGE)
    if pager:
        rows.append(pager)
    rows.append([_button("⌂ Меню", "help")])
    return "\n".join(lines), _kb(rows)


def _ticket_view(
    ticket: dict[str, Any], actor: int, staff: bool
) -> tuple[str, InlineKeyboardMarkup]:
    ident = ticket["id"]
    status = ticket["status"]
    owner = actor == ticket["customer_id"]
    assigned = actor == ticket["assignee"]
    active = status in {"open", "in_progress"}
    lines = [
        f"🎫 Заявка #{ident}",
        _clip(ticket["subject"], 160),
        f"Статус: {_label(status)}",
        "Оператор назначен" if ticket["assignee"] is not None else "Оператор ещё не назначен",
        "",
    ]
    if ticket["history"]:
        latest = ticket["history"][-1]
        lines.extend(
            [
                "Последнее сообщение",
                f"{_role(latest['role'])} · {latest['created_at']}",
                _clip(latest["body"], 650),
            ]
        )
    rows = [[_button("📖 История", "history", ident, 0), _button("↻ Обновить", "ticket", ident)]]
    if active and (owner or (staff and assigned)):
        rows.append([_button("💬 Ответить", "replyhelp", ident)])
    if staff and status == "open" and ticket["assignee"] is None and not owner:
        rows.append([_button("🙋 Принять", "claim", ident)])
    if staff and assigned and status == "in_progress":
        rows.append([_button("✓ Решить", "resolve", ident)])
    if (owner or (staff and assigned)) and status != "closed":
        rows.append([_button("🔒 Закрыть", "close", ident)])
    if (owner or (staff and assigned)) and status in {"closed", "resolved"}:
        rows.append([_button("↩ Переоткрыть", "reopen", ident)])
    if staff:
        rows.append([_button("📋 Журнал", "audit", ident, 0)])
    rows.append([_button("⌂ Меню", "help")])
    return "\n".join(lines), _kb(rows)


def _history_view(
    ticket: dict[str, Any], page: int, *, audit: bool
) -> tuple[str, InlineKeyboardMarkup]:
    ident = ticket["id"]
    items = ticket["audit" if audit else "history"]
    count = len(items)
    size = PAGE if audit else HISTORY_PAGE
    page = min(page, max(0, (count - 1) // size))
    title = f"#{ident} · " + ("Журнал событий" if audit else "Переписка")
    lines = [title, f"Страница {page + 1}/{max(1, (count + size - 1) // size)}", ""]
    # Display latest entries first; full message bodies remain accessible.
    for item in list(reversed(items))[page * size : (page + 1) * size]:
        if audit:
            lines.append(
                f"{item['created_at']} · пользователь {item['actor']}\n{_action(item['action'])}"
            )
        else:
            lines.append(f"{_role(item['role'])} · {item['created_at']}\n{item['body']}")
        lines.append("")
    if not count:
        lines.append("Здесь пока ничего нет.")
    rows = []
    pager = _paging("audit" if audit else "history", (ident,), page, count, size)
    if pager:
        rows.append(pager)
    rows.append([_button("‹ Заявка", "ticket", ident)])
    return "\n".join(lines), _kb(rows)


def build_router(storage: Storage) -> Router:
    """Build an isolated router. Each mutating event uses an immutable Telegram event key."""
    router = Router(name="helpdesk")
    router.message.filter(F.chat.type == ChatType.PRIVATE)
    router.callback_query.filter(F.message.chat.type == ChatType.PRIVATE)

    def is_staff(actor: int) -> bool:
        return actor in storage.staff_ids

    async def worker(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        return await asyncio.to_thread(fn, *args, **kwargs)

    async def send(message: Message, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
        # Conservative Telegram limit: 1,900 code points are at most 3,800 UTF-16 units.
        # Avoid dropping any part of the customer's conversation.
        chunks = [text[i : i + 1900] for i in range(0, len(text), 1900)] or [" "]
        for index, chunk in enumerate(chunks):
            await message.answer(
                chunk,
                reply_markup=markup if index == len(chunks) - 1 else None,
                parse_mode=None,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )

    async def show_list(message: Message, actor: int, page: int, queue: bool) -> None:
        tickets = await worker(storage.list_tickets, actor, queue=queue)
        text, markup = _list_view(tickets, page, queue, is_staff(actor))
        await send(message, text, markup)

    async def show_ticket(message: Message, actor: int, ident: int) -> None:
        ticket = await worker(storage.get_ticket, actor, ident)
        text, markup = _ticket_view(ticket, actor, is_staff(actor))
        await send(message, text, markup)

    async def show_history(
        message: Message, actor: int, ident: int, page: int, *, audit: bool
    ) -> None:
        if audit and not is_staff(actor):
            raise AccessDenied("staff access required")
        ticket = await worker(storage.get_ticket, actor, ident)
        text, markup = _history_view(ticket, page, audit=audit)
        await send(message, text, markup)

    async def mutate(actor: int, ident: int, action: str, event: str) -> bool:
        if action == "claim":
            return await worker(storage.claim, actor, ident, event)
        status = {"resolve": "resolved", "close": "closed", "reopen": "open"}[action]
        return await worker(storage.change_status, actor, ident, status, event)

    async def help_handler(message: Message) -> None:
        if message.from_user is not None:
            staff = is_staff(_identity(message))
            await send(message, _help(staff), _menu(staff))

    router.message.register(help_handler, CommandStart())
    router.message.register(help_handler, Command("help"))

    @router.message(Command("new"))
    async def new_handler(message: Message, command: CommandObject) -> None:
        if message.from_user is None:
            return
        try:
            actor = _identity(message)
            subject, sep, body = (command.args or "").partition("|")
            if not sep or not subject.strip() or not body.strip():
                await send(
                    message,
                    "Формат: /new Тема | Опишите вопрос\n"
                    "Тема — до 120, сообщение — до 3000 символов.\n\n"
                    "Пример: /new Вход в аккаунт | Не получается войти.",
                )
                return
            ident = await worker(
                storage.create_ticket, actor, subject.strip(), body.strip(), _event(message)
            )
            await send(
                message,
                f"✅ Заявка #{ident} открыта. Отслеживайте её через /ticket {ident}.",
                _kb([[_button("Открыть заявку", "ticket", ident)]]),
            )
        except ERRORS as exc:
            await send(message, _error(exc))

    @router.message(Command("tickets", "queue"))
    async def list_handler(message: Message, command: CommandObject) -> None:
        try:
            await show_list(message, _identity(message), 0, command.command == "queue")
        except ERRORS as exc:
            await send(message, _error(exc))

    @router.message(Command("ticket", "audit", "history"))
    async def ticket_handler(message: Message, command: CommandObject) -> None:
        try:
            actor, ident = _identity(message), _positive_id(command.args)
            if command.command == "ticket":
                await show_ticket(message, actor, ident)
            else:
                await show_history(message, actor, ident, 0, audit=command.command == "audit")
        except ERRORS as exc:
            await send(message, _error(exc))

    @router.message(Command("reply"))
    async def reply_handler(message: Message, command: CommandObject) -> None:
        try:
            parts = (command.args or "").split(maxsplit=1)
            if len(parts) != 2:
                await send(message, "Формат: /reply 12 Сообщение")
                return
            actor, ident = _identity(message), _positive_id(parts[0])
            await worker(storage.reply, actor, ident, parts[1].strip(), _event(message))
            await send(
                message,
                f"✅ Ответ сохранён в заявке #{ident}.",
                _kb([[_button("Открыть заявку", "ticket", ident)]]),
            )
        except ERRORS as exc:
            await send(message, _error(exc))

    @router.message(Command("claim", "resolve", "close", "reopen"))
    async def state_handler(message: Message, command: CommandObject) -> None:
        try:
            actor, ident = _identity(message), _positive_id(command.args)
            changed = await mutate(actor, ident, command.command, _event(message))
            await send(
                message,
                "✅ Заявка обновлена."
                if changed
                else "Заявка не изменилась. Обновите её карточку, чтобы увидеть текущий статус.",
            )
            await show_ticket(message, actor, ident)
        except ERRORS as exc:
            await send(message, _error(exc))

    @router.callback_query(F.data.startswith("hd:"))
    async def callback_handler(query: CallbackQuery) -> None:
        message = query.message
        if not isinstance(message, Message) or message.chat.id != query.from_user.id:
            await query.answer("Используйте личный чат с ботом.", show_alert=True)
            return
        actor = query.from_user.id
        try:
            _, action, *args = (query.data or "").split(":")
            if action == "help" and not args:
                await send(message, _help(is_staff(actor)), _menu(is_staff(actor)))
            elif action == "newhelp" and not args:
                await send(
                    message,
                    "Отправьте /new Тема | Опишите вопрос\nПример: /new Оплата | Мне нужен счёт.",
                )
            elif action in {"queue", "tickets"} and len(args) == 1:
                await show_list(message, actor, _page(args[0]), action == "queue")
            elif action == "ticket" and len(args) == 1:
                await show_ticket(message, actor, _positive_id(args[0]))
            elif action in {"history", "audit"} and len(args) == 2:
                await show_history(
                    message, actor, _positive_id(args[0]), _page(args[1]), audit=action == "audit"
                )
            elif action == "replyhelp" and len(args) == 1:
                ident = _positive_id(args[0])
                ticket = await worker(storage.get_ticket, actor, ident)
                if ticket["customer_id"] != actor and ticket["assignee"] != actor:
                    raise AccessDenied("not assigned")
                if ticket["status"] not in {"open", "in_progress"}:
                    raise InvalidAction("ticket inactive")
                await send(message, f"Отправьте /reply {ident} Сообщение")
            elif action in {"claim", "resolve", "close", "reopen"} and len(args) == 1:
                ident = _positive_id(args[0])
                changed = await mutate(actor, ident, action, _callback_event(query))
                await send(
                    message,
                    "✅ Заявка обновлена."
                    if changed
                    else "Заявка не изменилась. Обновите её карточку, чтобы увидеть текущий статус.",
                )
                await show_ticket(message, actor, ident)
            else:
                raise ValueError("invalid callback")
        except ERRORS as exc:
            await query.answer(_error(exc), show_alert=True)
            return
        await query.answer()

    @router.message()
    async def fallback(message: Message) -> None:
        if message.from_user is not None:
            staff = is_staff(_identity(message))
            await send(
                message,
                "Выберите действие ниже или отправьте /help. "
                "Для ответа на заявку: /reply 12 Сообщение.",
                _menu(staff),
            )

    return router
