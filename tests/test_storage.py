from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from helpdesk.storage import AccessDenied, InvalidAction, NotFound, Storage


@pytest.fixture
def store(tmp_path: Path) -> Storage:
    storage = Storage(tmp_path / "helpdesk.sqlite", {10, 11})
    storage.initialize()
    return storage


def test_create_and_read_isolated_customer(store: Storage) -> None:
    ticket = store.create_ticket(1, "Ошибка входа", "Не могу войти", "create")
    assert store.list_tickets(1)[0]["id"] == ticket
    assert store.list_tickets(2) == []
    assert store.list_tickets(10) == []
    assert store.list_tickets(10, queue=True)[0]["customer_id"] == 1
    assert store.get_ticket(1, ticket)["history"][0]["role"] == "customer"
    assert store.get_ticket(10, ticket)["audit"][0]["action"] == "created"
    with pytest.raises(NotFound):
        store.get_ticket(2, ticket)
    with pytest.raises(AccessDenied):
        store.list_tickets(1, queue=True)
    with pytest.raises(AccessDenied):
        store.claim(1, ticket, "claim")
    with pytest.raises(NotFound):
        store.reply(2, ticket, "Привет", "forbidden-reply")
    with pytest.raises(NotFound):
        store.change_status(2, ticket, "closed", "forbidden-close")


def test_replay_is_idempotent_and_bound_to_event_payload(store: Storage) -> None:
    ticket = store.create_ticket(1, "subject", "body", "event-1")
    assert ticket == store.create_ticket(1, "subject", "body", "event-1")
    assert len(store.list_tickets(1)) == 1
    with pytest.raises(InvalidAction):
        store.create_ticket(2, "subject", "body", "event-1")
    with pytest.raises(InvalidAction):
        store.create_ticket(1, "different subject", "body", "event-1")
    assert store.claim(10, ticket, "claim") is True
    assert store.claim(10, ticket, "claim") is True
    assert store.reply(1, ticket, "one reply", "reply") is True
    assert store.reply(1, ticket, "one reply", "reply") is True
    assert len(store.get_ticket(1, ticket)["history"]) == 2
    assert [event["action"] for event in store.get_ticket(1, ticket)["audit"]] == [
        "created",
        "claimed",
        "replied",
    ]
    assert len(store.lease_outbox()) == 4  # 2 creation, 1 claim, 1 reply


def test_concurrent_claim_exactly_one_winner(store: Storage) -> None:
    ticket = store.create_ticket(1, "subject", "body", "create")
    second = Storage(store.path, {10, 11})
    barrier = Barrier(2)

    def claim(storage: Storage, actor: int) -> bool:
        barrier.wait(timeout=5)
        return storage.claim(actor, ticket, f"claim-{actor}")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(claim, store, 10)
        other = pool.submit(claim, second, 11)
        results = [first.result(timeout=10), other.result(timeout=10)]
    assert sum(results) == 1
    item = store.get_ticket(1, ticket)
    assert item["status"] == "in_progress"
    assert item["assignee"] == (10 if results[0] else 11)
    assert len([row for row in item["audit"] if row["action"] == "claimed"]) == 1
    assert len(store.lease_outbox()) == 3


def test_concurrent_duplicate_create_only_one_record(store: Storage) -> None:
    second = Storage(store.path, {10, 11})
    barrier = Barrier(2)

    def create(storage: Storage) -> int:
        barrier.wait(timeout=5)
        return storage.create_ticket(1, "subject", "body", "same-update")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(create, store)
        other = pool.submit(create, second)
        assert first.result(timeout=10) == other.result(timeout=10)
    assert len(store.list_tickets(1)) == 1
    assert len(store.lease_outbox()) == 2


def test_staff_ownership_and_state_machine(store: Storage) -> None:
    ticket = store.create_ticket(1, "subject", "body", "create")
    with pytest.raises(AccessDenied):
        store.reply(10, ticket, "before claim", "reply-0")
    with pytest.raises(InvalidAction):
        store.change_status(1, ticket, "resolved", "resolve-0")
    assert store.reply(1, ticket, "customer before claim", "customer-0")
    assert store.claim(10, ticket, "claim")
    assert store.list_tickets(10)[0]["id"] == ticket
    assert not store.claim(11, ticket, "claim-2")
    with pytest.raises(AccessDenied):
        store.reply(11, ticket, "wrong owner", "other-reply")
    with pytest.raises(AccessDenied):
        store.change_status(11, ticket, "closed", "other-close")
    assert store.reply(10, ticket, "Оператор отвечает", "reply")
    assert store.change_status(10, ticket, "resolved", "resolve")
    with pytest.raises(InvalidAction):
        store.reply(1, ticket, "closed", "reply-2")
    assert store.change_status(1, ticket, "closed", "close")
    assert not store.change_status(1, ticket, "closed", "close-again")
    assert store.change_status(1, ticket, "open", "reopen")
    assert store.get_ticket(1, ticket)["assignee"] is None
    assert store.list_tickets(10) == []
    assert store.claim(11, ticket, "claim-after-reopen")
    assert store.get_ticket(1, ticket)["assignee"] == 11
    assert store.get_ticket(1, ticket)["history"][-1]["role"] == "staff"


def test_concurrent_reply_close_is_serialized(store: Storage) -> None:
    ticket = store.create_ticket(1, "subject", "body", "create")
    store.claim(10, ticket, "claim")
    second = Storage(store.path, {10, 11})
    barrier = Barrier(2)

    def reply() -> bool:
        barrier.wait(timeout=5)
        try:
            return store.reply(10, ticket, "response", "reply")
        except InvalidAction:
            return False

    def close() -> bool:
        barrier.wait(timeout=5)
        return second.change_status(1, ticket, "closed", "close")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(reply)
        other = pool.submit(close)
        replied = first.result(timeout=10)
        assert other.result(timeout=10)
    item = store.get_ticket(1, ticket)
    assert item["status"] == "closed"
    assert len(item["history"]) == (2 if replied else 1)
    assert item["audit"][-1]["action"] == "status:in_progress->closed"


def test_outbox_leases_are_atomic_and_acknowledgements_fenced(store: Storage) -> None:
    store.create_ticket(1, "sensitive subject", "sensitive body", "create")
    second = Storage(store.path, {10, 11})
    barrier = Barrier(2)

    def lease(storage: Storage) -> list[dict]:
        barrier.wait(timeout=5)
        return storage.lease_outbox(limit=1)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(lease, store)
        other = pool.submit(lease, second)
        a, b = first.result(timeout=10)[0], other.result(timeout=10)[0]
    assert a["id"] != b["id"]
    assert a["attempts"] == b["attempts"] == 1
    assert "sensitive" not in a["text"] + b["text"]
    assert store.lease_outbox() == []
    assert not store.ack_outbox(a["id"], "wrong-token")
    assert store.fail_outbox(a["id"], a["lease_token"], 0)
    retry = second.lease_outbox()[0]
    assert retry["id"] == a["id"]
    assert retry["attempts"] == 2
    assert retry["lease_token"] != a["lease_token"]
    assert not store.ack_outbox(a["id"], a["lease_token"])
    assert second.ack_outbox(retry["id"], retry["lease_token"])
    assert store.fail_outbox(b["id"], b["lease_token"], 0, permanent=True)
    assert store.lease_outbox() == []


def test_expired_outbox_lease_recovers(store: Storage, monkeypatch: pytest.MonkeyPatch) -> None:
    # Move the storage module's wall clock without real sleeps.
    import helpdesk.storage as module

    monkeypatch.setattr(module.time, "time", lambda: 10.0)
    store.create_ticket(1, "subject", "body", "create")
    old = store.lease_outbox(limit=1, lease_seconds=30)[0]
    monkeypatch.setattr(module.time, "time", lambda: 41.0)
    recovered = store.lease_outbox(limit=1)[0]
    assert recovered["id"] == old["id"]
    assert recovered["lease_token"] != old["lease_token"]
    assert not store.ack_outbox(old["id"], old["lease_token"])
    assert store.ack_outbox(recovered["id"], recovered["lease_token"])


@pytest.mark.parametrize("subject,body", [("", "text"), ("x" * 121, "text"), ("valid", "x" * 3001)])
def test_input_limits(store: Storage, subject: str, body: str) -> None:
    with pytest.raises(ValueError):
        store.create_ticket(1, subject, body, "create")
    assert store.list_tickets(1) == []
    assert store.lease_outbox() == []
