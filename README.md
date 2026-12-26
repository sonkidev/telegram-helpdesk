# Telegram Helpdesk

A small transactional support desk with durable tickets, a shared queue and an audit log. Built as an AI-assisted portfolio project for human code review.

## Domain model

- Customers own tickets and their message histories.
- A staff allowlist grants queue visibility. An operator atomically claims an unassigned ticket, becoming its only staff writer.
- Tickets move between `open`, `in_progress`, `resolved` and `closed`. Reopening resets the assignment and the ticket returns to the shared queue.
- SQLite serializes ticket mutations and persists their audit entries and notification outbox together. No network calls run inside a transaction.
