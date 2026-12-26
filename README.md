# Telegram Helpdesk

A small transactional support desk with durable tickets, a shared queue and an audit log. Built as an AI-assisted portfolio project for human code review.

## Domain model

- Customers own tickets and their message histories.
- A staff allowlist grants queue visibility. An operator atomically claims an unassigned ticket, becoming its only staff writer.
- Tickets move between `open`, `in_progress`, `resolved` and `closed`. Reopening resets the assignment and the ticket returns to the shared queue.
- SQLite serializes ticket mutations and persists their audit entries and notification outbox together. No network calls run inside a transaction.

## Run locally

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/). Install the locked dependencies, then run an entirely offline walkthrough using fictional accounts and a disposable SQLite database:

```sh
uv sync --locked
uv run --locked helpdesk demo
uv run --locked pytest -q
uv run --locked ruff check .
uv run --locked ruff format --check .
```

To try the Russian-language Telegram interface with a dedicated **test bot**, create a token via BotFather and get the numeric Telegram user IDs for the members of your support team. Never paste those secrets in the repository or chat.

```sh
cp .env.example .env
chmod 600 .env
# Edit .env: BOT_TOKEN, STAFF_IDS (comma-separated numeric IDs), DATABASE_PATH
uv run --locked helpdesk init
uv run --locked helpdesk run
```

Stop with Ctrl+C. Use **one polling process per bot token**. Each operator/customer must start a conversation with the bot before the bot can send private notifications to that user. Test with separate customer and operator accounts. Use a new database for experiments. No real Telegram API calls are made by the tests or demo.

## Bot workflow (Russian UI)

The customer opens `/start` or `/help`, gets a compact inline menu, creates an appeal using `/new Тема | Вопрос`, browses `/tickets`, and opens `/ticket 1`. The customer can read messages using `/history 1`, reply via `/reply 1 Текст`, and close/reopen via the buttons or `/close 1` and `/reopen 1`.

An allowlisted operator additionally gets `/queue`, `/claim 1`, `/resolve 1` and `/audit 1` to inspect a ticket's audit log. Claiming is the only assignment mechanism; the first operator to successfully claim wins. Only the ticket owner and assigned operator can change or reply to it. Other operators can inspect the queue and ticket history, but cannot send replies or change those tickets. An operator can also create a personal ticket and cannot claim it.

| Transition | Who |
| :--- | :--- |
| New → open | Any customer |
| Open → in progress | One staff member atomically claims, excluding the owner |
| In progress → resolved | Assigned operator only |
| Open, in progress or resolved → closed | Owner or assigned operator |
| Resolved or closed → open | Owner or previously assigned operator; clears assignment |

Replies are allowed only while a ticket is open or in progress. Pre-assignment customer messages alert the team; assigned conversations alert the other party. Identical Telegram event IDs do not create duplicate domain messages, audit entries or notifications. An event ID cannot be reused with a different operation, actor or payload. Repeated presses on stale claim buttons cannot claim an already assigned ticket.

## Architecture and design notes

```text
Telegram update (private chat)
          │
          ▼
 aiogram handlers ── validate input + derive actor/event key
          │  asyncio.to_thread
          ▼
 SQLite storage ─── BEGIN IMMEDIATE / idempotency key / permissions
          │
          ├── tickets, messages, audit
          └── notification outbox  ─── lease / sender / ack / retry
                                          │
                                          ▼
                                       Telegram
```

`storage.py` owns invariants and authorization, not the UI. Each operation creates its own SQLite connection, and writers acquire the lock before reading mutable state. The database constraints are a second line of defense. A handler invokes the synchronous repository in a worker thread to avoid blocking the event loop.

The outbox stores generic ticket notifications without subject, message bodies or customer identifiers. It is written in the very same transaction as domain mutations. A worker leases one message at a time, retries transient errors with capped exponential backoff, honors Telegram flood waits, and marks permanent failures. The lease token fences stale acknowledgements. The bot's direct command responses are not queued and can be repeated if an incoming update is delivered twice. Telegram sends cannot be made exactly-once: a crash after a successful send and before recording acknowledgement may produce a duplicate notification after the lease expires. Delayed retry can reorder notifications; the ticket view remains the source of truth. Polling resumes normally after a process restart; exactly-once incoming update handling is not a guarantee of Telegram polling.

## Security and scope

- Staff membership is set in the environment; it cannot be changed through the bot. Restart to apply changes. Trust the staff allowlist: all authorized staff may read support histories. Keep one deployment per database/token and manage roles deliberately.
- Plain-text messages; filter to private chats. Storage uses bound SQL parameters, validates action and actor, and treats foreign customer ticket IDs as unavailable. Input is bounded, and history is paginated in the interface. Notifications intentionally omit private message contents.
- Database files and tokens are local sensitive data. The CLI restricts newly created files (Unix). Use a private directory and secure backup; delete test data when finished. SQLite is not encryption. Before real deployment agree on retention, operator access, consent/disclosure and backup/restore policies. Do not collect passwords, card details or other secrets in support tickets.
- This portfolio version is text-only, single-team, single polling process. No attachments, internal notes, SLA analytics, external CRM, multi-tenant routing or public API. Staff reassignment is done by closing/reopening a ticket. History/queue UI pages are generated from a repository snapshot; large multi-team installations should add SQL pagination, schema migrations, monitoring and a retention policy before production use. Permanent notification failures are retained in SQLite for operator maintenance.

## Suggested review order

1. `src/helpdesk/storage.py`: check access controls, `BEGIN IMMEDIATE`, event identity, state machine, and notification writes.
2. `tests/test_storage.py`: reproduce competing claims, duplicate create/replies, ownership and state races, lease expiry/fencing.
3. `src/helpdesk/handlers.py` and `tests/test_handlers.py`: check private Telegram dispatch and callback authorization; see that the same domain rules protect commands and buttons.
4. `src/helpdesk/outbox.py` and `tests/test_runtime.py`: retry and acknowledgement semantics, offline smoke, explicit limitations.
5. Try the offline demo, then a manually configured test bot if desired. Review before publishing or deploying.
