"""Transactional SQLite repository. All public operations are thread-safe."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import TypeVar


class AccessDenied(Exception):
    """The caller is not authorized to perform the requested operation."""


class InvalidAction(Exception):
    """The action conflicts with the current state or a replayed event."""


class NotFound(Exception):
    """The requested ticket does not exist."""


T = TypeVar("T", int, bool)
NOW = "strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"
ACTIVE = {"open", "in_progress"}
STATUS_LABEL = {
    "open": "Открыта",
    "in_progress": "В работе",
    "resolved": "Решена",
    "closed": "Закрыта",
}
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id INTEGER NOT NULL CHECK(customer_id > 0),
    subject TEXT NOT NULL CHECK(length(subject) BETWEEN 1 AND 120),
    status TEXT NOT NULL CHECK(status IN ('open','in_progress','resolved','closed')),
    assignee INTEGER CHECK(assignee > 0),
    created_at TEXT NOT NULL DEFAULT ({NOW}),
    updated_at TEXT NOT NULL DEFAULT ({NOW}),
    CHECK(status != 'open' OR assignee IS NULL),
    CHECK(status != 'in_progress' OR assignee IS NOT NULL),
    CHECK(assignee IS NULL OR assignee <> customer_id)
);
CREATE INDEX IF NOT EXISTS tickets_customer ON tickets(customer_id, id DESC);
CREATE INDEX IF NOT EXISTS tickets_queue ON tickets(status, id);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER NOT NULL REFERENCES tickets(id),
    actor INTEGER NOT NULL CHECK(actor > 0),
    role TEXT NOT NULL CHECK(role IN ('customer','staff')),
    body TEXT NOT NULL CHECK(length(body) BETWEEN 1 AND 3000),
    created_at TEXT NOT NULL DEFAULT ({NOW})
);
CREATE INDEX IF NOT EXISTS messages_ticket ON messages(ticket_id, id);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER NOT NULL REFERENCES tickets(id),
    actor INTEGER NOT NULL CHECK(actor > 0),
    action TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT ({NOW})
);
CREATE INDEX IF NOT EXISTS audit_ticket ON audit(ticket_id, id);
CREATE TABLE IF NOT EXISTS events (
    event TEXT PRIMARY KEY,
    actor INTEGER NOT NULL,
    action TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    result TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL CHECK(chat_id > 0),
    text TEXT NOT NULL CHECK(length(text) <= 3500),
    available_at REAL NOT NULL,
    lease_token TEXT,
    lease_until REAL,
    attempts INTEGER NOT NULL DEFAULT 0,
    sent_at REAL,
    failed_at REAL,
    CHECK((lease_token IS NULL) = (lease_until IS NULL))
);
CREATE INDEX IF NOT EXISTS outbox_due ON outbox(available_at, id)
    WHERE sent_at IS NULL AND failed_at IS NULL;
"""


class Storage:
    def __init__(self, path: str | Path, staff_ids: set[int]) -> None:
        self.path = str(path)
        self.staff_ids = frozenset(staff_ids)

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 15000")
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def initialize(self) -> None:
        # WAL mode is persistent for the database. A transaction cannot change it.
        connection = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        try:
            connection.execute("PRAGMA busy_timeout = 15000")
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA foreign_keys = ON")
            connection.executescript("BEGIN IMMEDIATE;" + SCHEMA + "COMMIT;")
        finally:
            connection.close()

    @staticmethod
    def _text(text: str, limit: int) -> str:
        clean = text.strip()
        if not clean or len(clean) > limit or "\x00" in clean:
            raise ValueError(f"Текст должен содержать от 1 до {limit} символов.")
        return clean

    @staticmethod
    def _validate_actor(actor: int) -> None:
        if type(actor) is not int or actor <= 0 or actor >= 2**63:
            raise AccessDenied("Некорректный пользователь.")

    def _event(
        self,
        actor: int,
        action: str,
        event: str,
        args: Sequence[object],
        operation: Callable[[sqlite3.Connection], T],
    ) -> T:
        self._validate_actor(actor)
        if not isinstance(event, str) or not event or len(event) > 200 or "\x00" in event:
            raise ValueError("Некорректный идентификатор события.")
        # Persist a digest, not a second copy of message/subject text.
        fingerprint = hashlib.sha256(json.dumps(args, ensure_ascii=False).encode()).hexdigest()
        with self._connection(write=True) as conn:
            previous = conn.execute(
                "SELECT actor, action, fingerprint, result FROM events WHERE event = ?", (event,)
            ).fetchone()
            if previous is not None:
                if (previous["actor"], previous["action"], previous["fingerprint"]) != (
                    actor,
                    action,
                    fingerprint,
                ):
                    raise InvalidAction("Событие уже использовано для другой операции.")
                return json.loads(previous["result"])
            result = operation(conn)
            conn.execute(
                "INSERT INTO events(event,actor,action,fingerprint,result) VALUES (?,?,?,?,?)",
                (event, actor, action, fingerprint, json.dumps(result)),
            )
            return result

    @staticmethod
    def _ticket(conn: sqlite3.Connection, ticket_id: int) -> sqlite3.Row:
        if type(ticket_id) is not int or not 0 < ticket_id < 2**63:
            raise NotFound("Заявка не найдена.")
        ticket = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        if ticket is None:
            raise NotFound("Заявка не найдена.")
        return ticket

    def _read(self, conn: sqlite3.Connection, actor: int, ticket_id: int) -> sqlite3.Row:
        self._validate_actor(actor)
        ticket = self._ticket(conn, ticket_id)
        if actor not in self.staff_ids and ticket["customer_id"] != actor:
            # Avoid confirming that identifiers belonging to other users exist.
            raise NotFound("Заявка не найдена.")
        return ticket

    def _role(self, ticket: sqlite3.Row, actor: int) -> str:
        if ticket["customer_id"] == actor:
            return "customer"
        if actor in self.staff_ids and ticket["assignee"] == actor:
            return "staff"
        raise AccessDenied("Действие доступно только автору или назначенному оператору.")

    @staticmethod
    def _audit(conn: sqlite3.Connection, ticket_id: int, actor: int, action: str) -> None:
        conn.execute(
            "INSERT INTO audit(ticket_id,actor,action) VALUES (?,?,?)", (ticket_id, actor, action)
        )

    @staticmethod
    def _notify(conn: sqlite3.Connection, recipients: set[int], text: str, *, actor: int) -> None:
        # Notifications intentionally omit message contents, subject, and Telegram identities.
        conn.executemany(
            "INSERT INTO outbox(chat_id,text,available_at) VALUES (?,?,?)",
            [(recipient, text, time.time()) for recipient in sorted(recipients - {actor})],
        )

    def create_ticket(self, actor: int, subject: str, body: str, event: str) -> int:
        subject = self._text(subject, 120)
        body = self._text(body, 3000)

        def create(conn: sqlite3.Connection) -> int:
            cursor = conn.execute(
                "INSERT INTO tickets(customer_id,subject,status) VALUES (?,?,'open')",
                (actor, subject),
            )
            ticket_id = cursor.lastrowid
            assert ticket_id is not None
            conn.execute(
                "INSERT INTO messages(ticket_id,actor,role,body) VALUES (?,?,'customer',?)",
                (ticket_id, actor, body),
            )
            self._audit(conn, ticket_id, actor, "created")
            self._notify(
                conn,
                set(self.staff_ids),
                f"Новая заявка #{ticket_id}. /ticket {ticket_id}",
                actor=actor,
            )
            return ticket_id

        return self._event(actor, "create", event, (subject, body), create)

    def list_tickets(self, actor: int, *, queue: bool = False) -> list[dict]:
        self._validate_actor(actor)
        with self._connection() as conn:
            if queue:
                if actor not in self.staff_ids:
                    raise AccessDenied("Очередь доступна только операторам.")
                rows = conn.execute(
                    "SELECT * FROM tickets ORDER BY CASE status WHEN 'open' THEN 0 WHEN 'in_progress' THEN 1 ELSE 2 END, id DESC"
                )
            elif actor in self.staff_ids:
                rows = conn.execute(
                    "SELECT * FROM tickets WHERE customer_id = ? OR assignee = ? ORDER BY id DESC",
                    (actor, actor),
                )
            else:
                rows = conn.execute(
                    "SELECT * FROM tickets WHERE customer_id = ? ORDER BY id DESC", (actor,)
                )
            return [dict(row) for row in rows]

    def get_ticket(self, actor: int, ticket_id: int) -> dict:
        with self._connection() as conn:
            ticket = dict(self._read(conn, actor, ticket_id))
            ticket["history"] = [
                dict(row)
                for row in conn.execute(
                    "SELECT actor,role,body,created_at FROM messages WHERE ticket_id = ? ORDER BY id",
                    (ticket_id,),
                )
            ]
            ticket["audit"] = [
                dict(row)
                for row in conn.execute(
                    "SELECT actor,action,created_at FROM audit WHERE ticket_id = ? ORDER BY id",
                    (ticket_id,),
                )
            ]
            return ticket

    def claim(self, actor: int, ticket_id: int, event: str) -> bool:
        if actor not in self.staff_ids:
            raise AccessDenied("Только оператор может принять заявку.")

        def act(conn: sqlite3.Connection) -> bool:
            ticket = self._ticket(conn, ticket_id)
            if ticket["customer_id"] == actor:
                raise InvalidAction("Нельзя принять собственную заявку.")
            cursor = conn.execute(
                f"UPDATE tickets SET assignee=?,status='in_progress',updated_at={NOW} "
                "WHERE id=? AND status='open' AND assignee IS NULL",
                (actor, ticket_id),
            )
            if cursor.rowcount != 1:
                return False
            self._audit(conn, ticket_id, actor, "claimed")
            self._notify(
                conn,
                {ticket["customer_id"]},
                f"Заявка #{ticket_id} принята оператором. /ticket {ticket_id}",
                actor=actor,
            )
            return True

        return self._event(actor, "claim", event, (ticket_id,), act)

    def reply(self, actor: int, ticket_id: int, body: str, event: str) -> bool:
        body = self._text(body, 3000)

        def act(conn: sqlite3.Connection) -> bool:
            ticket = self._read(conn, actor, ticket_id)
            role = self._role(ticket, actor)
            if ticket["status"] not in ACTIVE:
                raise InvalidAction("Сначала откройте заявку повторно.")
            conn.execute(
                "INSERT INTO messages(ticket_id,actor,role,body) VALUES (?,?,?,?)",
                (ticket_id, actor, role, body),
            )
            conn.execute(f"UPDATE tickets SET updated_at={NOW} WHERE id=?", (ticket_id,))
            self._audit(conn, ticket_id, actor, "replied")
            if role == "staff":
                recipients = {ticket["customer_id"]}
            elif ticket["assignee"] is not None:
                recipients = {ticket["assignee"]}
            else:
                recipients = set(self.staff_ids)
            self._notify(
                conn,
                recipients,
                f"Новое сообщение в заявке #{ticket_id}. /ticket {ticket_id}",
                actor=actor,
            )
            return True

        return self._event(actor, "reply", event, (ticket_id, body), act)

    def change_status(self, actor: int, ticket_id: int, status: str, event: str) -> bool:
        if status not in {"open", "resolved", "closed"}:
            raise InvalidAction("Недопустимый статус.")

        def act(conn: sqlite3.Connection) -> bool:
            ticket = self._read(conn, actor, ticket_id)
            role = self._role(ticket, actor)
            before = ticket["status"]
            if status == before:
                return False
            allowed = (
                (status == "open" and before in {"resolved", "closed"})
                or (status == "closed" and before in {"open", "in_progress", "resolved"})
                or (status == "resolved" and before == "in_progress" and role == "staff")
            )
            if not allowed:
                raise InvalidAction("Переход к этому статусу недоступен.")
            assignee = None if status == "open" else ticket["assignee"]
            conn.execute(
                f"UPDATE tickets SET status=?,assignee=?,updated_at={NOW} WHERE id=?",
                (status, assignee, ticket_id),
            )
            self._audit(conn, ticket_id, actor, f"status:{before}->{status}")
            recipients = {ticket["customer_id"]}
            if status == "open" or ticket["assignee"] is None:
                recipients.update(self.staff_ids)
            else:
                recipients.add(ticket["assignee"])
            self._notify(
                conn,
                recipients,
                f"Заявка #{ticket_id}: {STATUS_LABEL[status]}. /ticket {ticket_id}",
                actor=actor,
            )
            return True

        return self._event(actor, "status", event, (ticket_id, status), act)

    def lease_outbox(self, limit: int = 20, lease_seconds: float = 60) -> list[dict]:
        if limit <= 0 or limit > 100 or lease_seconds <= 0:
            raise ValueError("Некорректные параметры аренды.")
        now = time.time()
        with self._connection(write=True) as conn:
            rows = conn.execute(
                "SELECT id,chat_id,text,attempts FROM outbox WHERE sent_at IS NULL AND failed_at IS NULL "
                "AND available_at <= ? AND (lease_until IS NULL OR lease_until <= ?) ORDER BY id LIMIT ?",
                (now, now, limit),
            ).fetchall()
            leased = []
            for row in rows:
                token = uuid.uuid4().hex
                conn.execute(
                    "UPDATE outbox SET lease_token=?,lease_until=?,attempts=attempts+1 WHERE id=?",
                    (token, now + lease_seconds, row["id"]),
                )
                leased.append(dict(row) | {"lease_token": token, "attempts": row["attempts"] + 1})
            return leased

    def ack_outbox(self, id: int, lease_token: str) -> bool:
        with self._connection(write=True) as conn:
            cursor = conn.execute(
                "UPDATE outbox SET sent_at=?,lease_token=NULL,lease_until=NULL "
                "WHERE id=? AND lease_token=? AND sent_at IS NULL AND failed_at IS NULL",
                (time.time(), id, lease_token),
            )
            return cursor.rowcount == 1

    def fail_outbox(
        self, id: int, lease_token: str, delay_seconds: float, permanent: bool = False
    ) -> bool:
        if delay_seconds < 0:
            raise ValueError("Отрицательная задержка.")
        now = time.time()
        with self._connection(write=True) as conn:
            cursor = conn.execute(
                "UPDATE outbox SET available_at=?,failed_at=?,lease_token=NULL,lease_until=NULL "
                "WHERE id=? AND lease_token=? AND sent_at IS NULL AND failed_at IS NULL",
                (now + delay_seconds, now if permanent else None, id, lease_token),
            )
            return cursor.rowcount == 1
