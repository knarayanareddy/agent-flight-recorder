'''Producer client for AFR metadata event capture.

A producer uses :class:`CaptureClient` to send ``afr-event/1`` envelopes to
``/api/v1/projects/{project_id}/afr/events:batch`` with one idempotency key per
logical batch. Transport errors and 5xx responses retry with the same key, so
an uncertain attempt can never duplicate stored events.

The client only uses the public HTTP contract. It does not import server
services other than the pure capture-policy rule (kept identical locally to
avoid a heavy server import at producer runtime).
'''

from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable

import httpx

CAPTURE_POLICY = 'metadata_only:v1'
MAX_BATCH_EVENTS = 500
ALLOWED_EVENT_TYPES = {
    'run.started', 'run.finished', 'model.requested', 'model.responded',
    'tool.requested', 'tool.responded', 'tool.failed',
    'capture.dropped', 'approval.decided',
}


class CaptureError(RuntimeError):
    '''Raised when the capture API rejects a batch or stays unavailable.'''

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        problem: Any = None,
    ):
        super().__init__(message)
        self.status = status
        self.problem = problem


def deterministic_capture_policy_id(project_id: str) -> str:
    '''Return UUIDv5(project UUID, "metadata_only:v1"), the contract rule.'''
    return str(uuid.uuid5(uuid.UUID(str(project_id)), CAPTURE_POLICY))


def _uuid_text(value: Any, field: str) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError(f'{field} must be a valid UUID') from exc


def _observed_at_text(value: str | datetime | None) -> str:
    if value is None:
        parsed = datetime.now(timezone.utc)
    elif isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        raw = value.strip()
        if raw.endswith(('Z', 'z')):
            raw = raw[:-1] + '+00:00'
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise ValueError('observed_at must be an ISO-8601 date-time') from exc
    else:
        raise ValueError('observed_at must be an ISO-8601 date-time')
    if parsed.tzinfo is None:
        raise ValueError('observed_at must include a timezone offset')
    return parsed.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def build_event(
    project_id: str,
    run_id: str,
    producer_id: str,
    producer_seq: int,
    event_type: str,
    payload: dict[str, Any] | None = None,
    parent_event_id: str | None = None,
    observed_at: str | datetime | None = None,
    event_id: str | None = None,
) -> dict[str, Any]:
    '''Build a valid ``afr-event/1`` envelope for a project.

    ``project_id`` is needed for ``capture_policy_id``; the returned envelope
    is ready for :meth:`CaptureClient.send_batch`.
    '''
    if not isinstance(producer_id, str) or not 1 <= len(producer_id) <= 100:
        raise ValueError('producer_id must be a string of 1-100 characters')
    if isinstance(producer_seq, bool) or not isinstance(producer_seq, int) or producer_seq < 0:
        raise ValueError('producer_seq must be a non-negative integer')
    if event_type not in ALLOWED_EVENT_TYPES:
        raise ValueError(f'unsupported event_type {event_type}')
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise ValueError('payload must be an object')
    parent_text = (
        _uuid_text(parent_event_id, 'parent_event_id')
        if parent_event_id is not None else None
    )
    return {
        'schema_version': 'afr-event/1',
        'event_id': str(uuid.UUID(str(event_id))) if event_id else str(uuid.uuid4()),
        'run_id': _uuid_text(run_id, 'run_id'),
        'producer_id': producer_id,
        'producer_seq': producer_seq,
        'event_type': event_type,
        'observed_at': _observed_at_text(observed_at),
        'capture_policy_id': deterministic_capture_policy_id(project_id),
        'parent_event_id': parent_text,
        'payload': dict(payload),
    }


class CaptureClient:
    '''Synchronous HTTP client for AFR event capture.'''

    def __init__(
        self,
        base_url: str,
        project_id: str,
        bearer_token: str,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 15.0,
        max_retries: int = 3,
        retry_delay: float = 0.25,
    ):
        if not isinstance(bearer_token, str) or not bearer_token.strip():
            raise ValueError('bearer_token is required')
        if max_retries < 0:
            raise ValueError('max_retries must be non-negative')
        self.base_url = base_url.rstrip('/')
        self.project_id = _uuid_text(project_id, 'project_id')
        self.max_retries = int(max_retries)
        self.retry_delay = max(0.0, float(retry_delay))
        self._client = httpx.Client(
            base_url=self.base_url,
            headers={
                'Authorization': f'Bearer {bearer_token.strip()}',
                'Accept': 'application/json',
            },
            timeout=timeout,
            trust_env=False,
            follow_redirects=False,
            transport=transport,
        )

    @property
    def batch_path(self) -> str:
        return f'/api/v1/projects/{self.project_id}/afr/events:batch'

    def build_event(
        self,
        run_id: str,
        producer_id: str,
        producer_seq: int,
        event_type: str,
        payload: dict[str, Any] | None = None,
        parent_event_id: str | None = None,
        observed_at: str | datetime | None = None,
        event_id: str | None = None,
    ) -> dict[str, Any]:
        '''Build an event envelope bound to this client's project.'''
        return build_event(
            self.project_id, run_id, producer_id, producer_seq, event_type,
            payload=payload, parent_event_id=parent_event_id,
            observed_at=observed_at, event_id=event_id,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> 'CaptureClient':
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def send_batch(
        self,
        events: Iterable[dict[str, Any]],
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        '''Send one batch (1-500 events) and return the parsed 202 receipt.

        Transport errors and 5xx responses retry up to ``max_retries`` times
        with the same ``Idempotency-Key``. Any other status raises
        :class:`CaptureError` with the HTTP status and problem body.
        '''
        batch = list(events)
        if not 1 <= len(batch) <= MAX_BATCH_EVENTS:
            raise ValueError(f'batch must contain 1-{MAX_BATCH_EVENTS} events')
        for index, event in enumerate(batch):
            if not isinstance(event, dict):
                raise ValueError(f'event at index {index} must be an object')
            if event.get('schema_version') != 'afr-event/1':
                raise ValueError(f'event at index {index} must use schema_version afr-event/1')
        key = idempotency_key or str(uuid.uuid4())
        headers = {'Idempotency-Key': key}
        attempts = self.max_retries + 1
        last_error: Exception | None = None

        for attempt in range(attempts):
            if attempt:
                time.sleep(self.retry_delay * (2 ** (attempt - 1)))
            try:
                response = self._client.post(
                    self.batch_path,
                    json={'events': batch},
                    headers=headers,
                )
            except httpx.TransportError as exc:
                last_error = exc
                continue

            if response.status_code == 202:
                try:
                    receipt = response.json()
                except ValueError as exc:
                    raise CaptureError(
                        'capture API returned 202 with invalid JSON',
                        status=202,
                    ) from exc
                if not isinstance(receipt, dict):
                    raise CaptureError(
                        'capture API receipt must be a JSON object',
                        status=202,
                    )
                return receipt

            if response.status_code >= 500:
                last_error = None
                continue

            problem: Any = None
            try:
                parsed = response.json()
                problem = parsed if isinstance(parsed, dict) else {'detail': parsed}
            except ValueError:
                problem = {'detail': response.text[:500]}
            raise CaptureError(
                f'capture API rejected the batch with status {response.status_code}',
                status=response.status_code,
                problem=problem,
            )

        reason = f': {last_error}' if last_error else ''
        raise CaptureError(
            f'capture API unavailable after {attempts} attempt(s){reason}',
        )

    def begin_run(self, run_id: str, producer_id: str) -> 'RunCapture':
        '''Start a buffered run capture with automatic producer_seq values.'''
        return RunCapture(self, run_id, producer_id)


class RunCapture:
    '''Buffer events for one run and flush them in <=500-event chunks.'''

    def __init__(self, client: CaptureClient, run_id: str, producer_id: str):
        self._client = client
        self.run_id = _uuid_text(run_id, 'run_id')
        if not isinstance(producer_id, str) or not 1 <= len(producer_id) <= 100:
            raise ValueError('producer_id must be a string of 1-100 characters')
        self.producer_id = producer_id
        self._next_seq = 0
        self._buffer: list[dict[str, Any]] = []

    @property
    def pending(self) -> int:
        return len(self._buffer)

    def record(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        parent_event_id: str | None = None,
        observed_at: str | datetime | None = None,
    ) -> dict[str, Any]:
        '''Build and buffer the next event with an incremented sequence.'''
        event = build_event(
            self._client.project_id,
            self.run_id,
            self.producer_id,
            self._next_seq,
            event_type,
            payload=payload,
            parent_event_id=parent_event_id,
            observed_at=observed_at,
        )
        self._next_seq += 1
        self._buffer.append(event)
        return event

    def flush(self) -> list[dict[str, Any]]:
        '''Send buffered events in chunks and return one receipt per chunk.

        Each chunk uses its own idempotency key; retries of that chunk reuse
        the same key inside :meth:`CaptureClient.send_batch`. Sent events are
        removed only after their receipt arrives, so a failed flush keeps the
        unsent events buffered for a later retry.
        '''
        receipts: list[dict[str, Any]] = []
        while self._buffer:
            chunk = self._buffer[:MAX_BATCH_EVENTS]
            key = str(uuid.uuid4())
            receipt = self._client.send_batch(chunk, idempotency_key=key)
            receipts.append(receipt)
            del self._buffer[:len(chunk)]
        return receipts
