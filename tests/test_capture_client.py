'''Producer capture client tests (improvement #3).'''

from __future__ import annotations

import json
import uuid

import httpx
import pytest

from src.client.capture import (
    CaptureClient,
    CaptureError,
    RunCapture,
    build_event,
    deterministic_capture_policy_id,
)
from src.services.afr import deterministic_capture_policy_id as service_policy_id

PROJECT_ID = '00000000-0000-4000-8000-0000000000a1'
RUN_ID = '00000000-0000-4000-8000-0000000000b1'


def _client(handler, **kwargs) -> CaptureClient:
    transport = httpx.MockTransport(handler)
    return CaptureClient(
        'https://afr.example.test',
        PROJECT_ID,
        'test-bearer-token',
        transport=transport,
        retry_delay=0.0,
        **kwargs,
    )


def _receipt() -> dict:
    return {
        'accepted': [],
        'duplicates': [],
        'request_id': '00000000-0000-4000-8000-0000000000c1',
    }


def test_capture_policy_id_matches_service_rule():
    assert deterministic_capture_policy_id(PROJECT_ID) == service_policy_id(PROJECT_ID)
    assert deterministic_capture_policy_id(PROJECT_ID) != service_policy_id(
        '00000000-0000-4000-8000-0000000000a2'
    )


def test_build_event_produces_valid_envelope():
    parent = str(uuid.uuid4())
    event = build_event(
        PROJECT_ID,
        RUN_ID,
        'producer-1',
        0,
        'run.started',
        payload={'name': 'demo'},
        parent_event_id=parent,
        observed_at='2026-12-23T10:00:00+00:00',
    )
    assert event['schema_version'] == 'afr-event/1'
    assert event['run_id'] == RUN_ID
    assert event['producer_id'] == 'producer-1'
    assert event['producer_seq'] == 0
    assert event['event_type'] == 'run.started'
    assert event['observed_at'] == '2026-12-23T10:00:00Z'
    assert event['capture_policy_id'] == deterministic_capture_policy_id(PROJECT_ID)
    assert event['parent_event_id'] == parent
    assert event['payload'] == {'name': 'demo'}
    uuid.UUID(event['event_id'])
    with pytest.raises(ValueError):
        build_event(PROJECT_ID, RUN_ID, 'producer-1', 0, 'not.an.event')
    with pytest.raises(ValueError):
        build_event(PROJECT_ID, RUN_ID, 'producer-1', 0, 'run.started', payload=[])


def test_send_batch_posts_contract_path_with_headers():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(202, json=_receipt())

    event = build_event(PROJECT_ID, RUN_ID, 'producer-1', 0, 'run.started')
    with _client(handler) as client:
        receipt = client.send_batch([event], idempotency_key='11111111-1111-4111-8111-111111111111')

    assert receipt == _receipt()
    assert len(seen) == 1
    request = seen[0]
    assert request.method == 'POST'
    assert request.url.path == f'/api/v1/projects/{PROJECT_ID}/afr/events:batch'
    assert request.headers['Authorization'] == 'Bearer test-bearer-token'
    assert request.headers['Idempotency-Key'] == '11111111-1111-4111-8111-111111111111'
    assert json.loads(request.content) == {'events': [event]}


def test_send_batch_retries_5xx_with_same_idempotency_key():
    keys: list[str] = []
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        keys.append(request.headers['Idempotency-Key'])
        if calls == 1:
            return httpx.Response(503, json={'code': 'unavailable'})
        return httpx.Response(202, json=_receipt())

    event = build_event(PROJECT_ID, RUN_ID, 'producer-1', 0, 'run.started')
    with _client(handler, max_retries=2) as client:
        receipt = client.send_batch([event])

    assert receipt == _receipt()
    assert calls == 2
    assert keys[0] == keys[1]


def test_send_batch_retries_transport_error_then_succeeds():
    keys: list[str] = []
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        keys.append(request.headers['Idempotency-Key'])
        if calls == 1:
            raise httpx.ConnectError('connection reset', request=request)
        return httpx.Response(202, json=_receipt())

    event = build_event(PROJECT_ID, RUN_ID, 'producer-1', 0, 'run.started')
    with _client(handler) as client:
        client.send_batch([event])

    assert calls == 2
    assert keys[0] == keys[1]


def test_send_batch_returns_duplicate_receipt():
    receipt = {
        'accepted': [],
        'duplicates': ['00000000-0000-4000-8000-0000000000d1'],
        'request_id': '00000000-0000-4000-8000-0000000000c1',
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(202, json=receipt)

    event = build_event(PROJECT_ID, RUN_ID, 'producer-1', 0, 'run.started')
    with _client(handler) as client:
        assert client.send_batch([event]) == receipt


def test_send_batch_rejects_bad_batch_sizes():
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        return httpx.Response(202, json=_receipt())

    event = build_event(PROJECT_ID, RUN_ID, 'producer-1', 0, 'run.started')
    with _client(handler) as client:
        with pytest.raises(ValueError):
            client.send_batch([])
        with pytest.raises(ValueError):
            client.send_batch([event] * 501)
        with pytest.raises(ValueError):
            client.send_batch([{'event_id': 'not-valid'}])


def test_send_batch_raises_capture_error_on_non_202():
    problem = {'type': 'about:blank', 'title': 'Conflict', 'status': 409, 'code': 'conflict'}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json=problem)

    event = build_event(PROJECT_ID, RUN_ID, 'producer-1', 0, 'run.started')
    with _client(handler) as client:
        with pytest.raises(CaptureError) as excinfo:
            client.send_batch([event])
    assert excinfo.value.status == 409
    assert excinfo.value.problem == problem


def test_run_capture_sequences_events_and_flushes_in_chunks():
    requests: list[tuple[list[dict], str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append((body['events'], request.headers['Idempotency-Key']))
        accepted = [event['event_id'] for event in body['events']]
        return httpx.Response(202, json={
            'accepted': accepted,
            'duplicates': [],
            'request_id': str(uuid.uuid4()),
        })

    with _client(handler) as client:
        capture = client.begin_run(RUN_ID, 'producer-1')
        assert isinstance(capture, RunCapture)
        for _ in range(501):
            capture.record('model.requested', {'input_tokens': 3})
        assert capture.pending == 501
        receipts = capture.flush()
        assert capture.pending == 0
        assert capture.flush() == []

    assert len(receipts) == 2
    assert [len(events) for events, _ in requests] == [500, 1]
    assert [events[0]['producer_seq'] for events, _ in requests] == [0, 500]
    assert requests[1][0][0]['producer_seq'] == 500
    assert requests[0][1] != requests[1][1]
    assert len(receipts[0]['accepted']) == 500
    assert len(receipts[1]['accepted']) == 1
