"""Optional output publishing must not wait indefinitely for a silent broker."""

from typing import Any

import pytest
from celery.result import AsyncResult

from backend.celery_app import celery_app
from backend.utils.notes_output_generation import OutputDispatch


@pytest.mark.parametrize("extract_more", [False, True])
def test_output_producer_bounds_socket_waits_without_result_backend_contact(
    monkeypatch: pytest.MonkeyPatch, extract_more: bool
) -> None:
    published: dict[str, Any] = {}
    result = AsyncResult("queued-output", app=celery_app)

    def publish(name: str, **options: Any) -> AsyncResult:
        published.update(name=name, **options)
        return result

    monkeypatch.setattr(celery_app, "send_task", publish)
    request = OutputDispatch(12, 34, 56, "output-run", extract_more)
    assert request.publish() is result
    # Inspect the real Kombu connection at the publishing edge. Opening Redis
    # sockets (even to a silent TCP fixture) is forbidden by the suite guard.
    assert "connection" in published, (
        "Optional dispatch needs a bounded producer connection"
    )
    connection = published["connection"]
    assert connection.connect_timeout == 2
    assert connection.transport_options["socket_connect_timeout"] == 2
    assert connection.transport_options["socket_timeout"] == 2
    assert connection.transport_options["retry_on_timeout"] is False
    assert connection.transport_options["max_retries"] == 0
    assert published["retry"] is False
    assert published["ignore_result"] is True
    assert published["name"] == "backend.worker.tasks.generate_notes_output_task"
    assert published["args"] == [12, 34, 56, "output-run"]
    assert published["kwargs"] == ({"extract_more": True} if extract_more else None)
