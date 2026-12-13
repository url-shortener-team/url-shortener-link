import asyncio
import json
from datetime import datetime
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import OperationalError

from app import visit_consumer as consumer

EVENT = {
    "schema_version": 1,
    "event_id": "01939f2c-7b1e-7cc4-9a51-3b2f4c8d9e10",
    "link_id": "2f6b7c1e-3d4a-4f5b-8c9d-0e1f2a3b4c5d",
    "visited_at": "2026-12-09T12:34:56.789Z",
}


@pytest.mark.parametrize(
    "changes",
    [
        {"schema_version": 2},
        {"schema_version": True},
        {"schema_version": "1"},
        {"event_id": "bad"},
        {"link_id": None},
        {"visited_at": 123},
        {"visited_at": "2026-12-09T12:34:56.789"},
        {"visited_at": "2026-12-09T12:34:56.789+03:00"},
        {"visited_at": "2026-13-09T12:34:56.789Z"},
    ],
)
def test_bad_event(changes):
    with pytest.raises(ValidationError):
        consumer.Visit.model_validate_json(json.dumps(EVENT | changes))


@pytest.fixture
def delivery(monkeypatch):
    monkeypatch.setattr(consumer, "RETRY_DELAYS", (0, 0))
    return AsyncMock(body=json.dumps(EVENT).encode())


def test_retry_before_ack(monkeypatch, delivery):
    def save(*args):
        delivery.ack.assert_not_awaited()
        if write.call_count < 3:
            raise OperationalError("temporary", None, None)

    write = Mock(side_effect=save)
    monkeypatch.setattr(consumer, "record_visit", write)
    asyncio.run(consumer.handle_visit(delivery))
    assert write.call_count == 3
    write.assert_called_with(
        UUID(EVENT["event_id"]),
        UUID(EVENT["link_id"]),
        datetime.fromisoformat(EVENT["visited_at"]),
    )
    delivery.ack.assert_awaited_once_with()
    delivery.reject.assert_not_awaited()


def test_db_failure_rejected_after_limit(monkeypatch, delivery, caplog):
    write = Mock(side_effect=OperationalError("sensitive-data", None, None))
    monkeypatch.setattr(consumer, "record_visit", write)
    asyncio.run(consumer.handle_visit(delivery))
    assert write.call_count == 3
    delivery.reject.assert_awaited_once_with(requeue=False)
    delivery.ack.assert_not_awaited()
    assert "sensitive-data" not in caplog.text


def test_bad_json_rejected(monkeypatch, delivery, caplog):
    write = Mock()
    monkeypatch.setattr(consumer, "record_visit", write)
    delivery.body = b"not-json-secret"
    asyncio.run(consumer.handle_visit(delivery))
    write.assert_not_called()
    delivery.ack.assert_not_awaited()
    delivery.reject.assert_awaited_once_with(requeue=False)
    assert "not-json-secret" not in caplog.text


def test_lost_ack_propagates(monkeypatch, delivery):
    write = Mock()
    monkeypatch.setattr(consumer, "record_visit", write)
    delivery.ack.side_effect = ConnectionError()
    with pytest.raises(ConnectionError):
        asyncio.run(consumer.handle_visit(delivery))
    write.assert_called_once()
    delivery.reject.assert_not_awaited()
