'''Service-level cursor paging tests for every list endpoint.

These tests run without PostgreSQL: a fake async session returns pre-ordered
result pages and records the SQL statements so the tests can assert the keyset
predicate, ordering, over-fetch limit, and cursor binding for runs, events,
cases, and projects.
'''

from __future__ import annotations

from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import uuid

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy.dialects import postgresql

from src.core import paging
from src.core.config import settings
from src.core.database import get_db_session
from src.core.paging import decode_cursor, encode_cursor
from src.main import app
from src.models.afr import Case, Event, Run
from src.models.foundation import Project as ProjectRow
from src.services.afr import FlightRecorderService

TEST_ORG_ID = '00000000-0000-4000-8000-000000000000'
PROJECT_A = uuid.UUID('00000000-0000-4000-8000-0000000000a1')
PROJECT_B = uuid.UUID('00000000-0000-4000-8000-0000000000b2')
RUN_ID = uuid.UUID('00000000-0000-4000-8000-0000000000c3')
OTHER_RUN_ID = uuid.UUID('00000000-0000-4000-8000-0000000000c4')
AUTH_VIEWER = {'Authorization': 'Bearer test-token-viewer'}


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return list(self._rows)


class FakeSession:
    '''Minimal AsyncSession stand-in that records statements and serves pages.'''

    def __init__(self, *, scalar_results=None, rows_pages=None):
        self.statements = []
        self.executions = []
        self._scalar_results = deque(scalar_results or [])
        self._rows_pages = deque(rows_pages or [])

    async def scalar(self, statement):
        self.statements.append(statement)
        return self._scalar_results.popleft() if self._scalar_results else None

    async def scalars(self, statement):
        self.statements.append(statement)
        page = self._rows_pages.popleft() if self._rows_pages else []
        return _Rows(page)

    async def execute(self, statement, params=None):
        self.executions.append((statement, params))
        return None


@asynccontextmanager
async def _db_override(fake):
    async def _override():
        yield fake

    app.dependency_overrides[get_db_session] = _override
    try:
        yield
    finally:
        app.dependency_overrides.pop(get_db_session, None)


@pytest.fixture(autouse=True)
def _cursor_secret(monkeypatch):
    monkeypatch.setattr(settings, 'CURSOR_HMAC_SECRET', 'test-list-cursor-secret')


def _sql(statement) -> str:
    return str(statement.compile(dialect=postgresql.dialect()))


def _run(run_id: uuid.UUID, created_at: datetime, project_id=PROJECT_A) -> Run:
    return Run(
        id=run_id, project_id=project_id, state='recording', revision=1,
        event_count=0, completeness=[], verified_outcome='unscored',
        created_at=created_at,
    )


def _event(
    event_id: uuid.UUID, received_at: datetime, *,
    producer_id: str = 'producer-1', producer_seq: int = 0,
) -> Event:
    return Event(
        id=event_id, project_id=PROJECT_A, run_id=RUN_ID,
        producer_id=producer_id, producer_seq=producer_seq, event_type='run.started',
        observed_at=received_at, received_at=received_at,
        payload_sha256='a' * 64,
        envelope={
            'schema_version': 'afr-event/1',
            'capture_policy_id': None,
            'parent_event_id': None,
            'payload': {},
        },
    )


def _case(case_id: uuid.UUID, created_at: datetime) -> Case:
    return Case(
        id=case_id, project_id=PROJECT_A, run_id=RUN_ID, version=1,
        run_revision=1, manifest_sha256='a' * 64,
        definition={'name': 'case'}, created_at=created_at,
    )


def _project(project_id: uuid.UUID, created_at: datetime) -> ProjectRow:
    return ProjectRow(
        id=project_id, organization_id=uuid.UUID(TEST_ORG_ID), name='project',
        content_capture='metadata_only', external_transfer=False,
        revision=1, created_at=created_at,
    )


@pytest.mark.asyncio
async def test_list_runs_paginates_with_keyset_cursor():
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=1)
    r3 = _run(uuid.UUID('00000000-0000-4000-8000-000000000033'), t1)
    r2 = _run(uuid.UUID('00000000-0000-4000-8000-000000000032'), t0)
    r1 = _run(uuid.UUID('00000000-0000-4000-8000-000000000031'), t0)

    fake = FakeSession(rows_pages=[[r3, r2, r1]])
    page = await FlightRecorderService(fake).list_runs(
        str(PROJECT_A), limit=2,
    )
    assert [item['id'] for item in page['items']] == [str(r3.id), str(r2.id)]
    assert page['next_cursor'] is not None
    assert decode_cursor(
        page['next_cursor'], 'afr.runs', str(PROJECT_A), {}, sort_length=2,
    ) == [t0.isoformat(), str(r2.id)]

    first_query = fake.statements[0]
    first_sql = _sql(first_query)
    assert 'ORDER BY afr.runs.created_at DESC, afr.runs.id DESC' in first_sql
    assert 'afr.runs.created_at <' not in first_sql
    assert 3 in first_query.compile().params.values()

    fake_next = FakeSession(rows_pages=[[r1]])
    next_page = await FlightRecorderService(fake_next).list_runs(
        str(PROJECT_A), limit=2, cursor=page['next_cursor'],
    )
    assert [item['id'] for item in next_page['items']] == [str(r1.id)]
    assert next_page['next_cursor'] is None
    next_sql = _sql(fake_next.statements[0])
    assert 'afr.runs.created_at <' in next_sql
    assert 'afr.runs.id <' in next_sql
    assert 'ORDER BY afr.runs.created_at DESC, afr.runs.id DESC' in next_sql


@pytest.mark.asyncio
async def test_list_runs_rejects_malformed_cursor_and_wrong_project():
    fake = FakeSession()
    service = FlightRecorderService(fake)

    with pytest.raises(HTTPException) as exc:
        await service.list_runs(str(PROJECT_A), cursor='not-a-cursor')
    assert exc.value.status_code == 400
    assert exc.value.detail == {
        'code': 'invalid', 'message': 'invalid or expired cursor',
    }
    assert fake.statements == []

    cross_project = encode_cursor(
        'afr.runs', str(PROJECT_B), {},
        ['2026-01-01T00:00:00+00:00', str(uuid.uuid4())],
    )
    with pytest.raises(HTTPException) as exc:
        await service.list_runs(str(PROJECT_A), cursor=cross_project)
    assert exc.value.status_code == 400
    assert fake.statements == []


@pytest.mark.asyncio
async def test_list_events_paginates_and_filters_by_run():
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    run = _run(RUN_ID, t0)
    e1 = _event(
        uuid.UUID('00000000-0000-4000-8000-000000000041'), t0,
        producer_seq=0,
    )
    e2 = _event(
        uuid.UUID('00000000-0000-4000-8000-000000000042'), t0,
        producer_seq=1,
    )
    e3 = _event(
        uuid.UUID('00000000-0000-4000-8000-000000000043'),
        t0 + timedelta(seconds=1), producer_seq=2,
    )

    fake = FakeSession(scalar_results=[run], rows_pages=[[e1, e2, e3]])
    page = await FlightRecorderService(fake).list_events(
        str(RUN_ID), str(PROJECT_A), limit=2,
    )
    assert [item['event_id'] for item in page['items']] == [str(e1.id), str(e2.id)]
    assert page['next_cursor'] is not None
    assert decode_cursor(
        page['next_cursor'], 'afr.events', str(PROJECT_A),
        {'run_id': str(RUN_ID)}, sort_length=4,
    ) == [
        e2.received_at.isoformat(), e2.producer_id,
        str(e2.producer_seq), str(e2.id),
    ]

    list_query = fake.statements[1]
    list_sql = _sql(list_query)
    assert (
        'ORDER BY afr.events.received_at ASC, afr.events.producer_id ASC, '
        'afr.events.producer_seq ASC, afr.events.id ASC'
    ) in list_sql
    assert 'afr.events.run_id =' in list_sql
    assert 'afr.events.project_id =' in list_sql
    assert 3 in list_query.compile().params.values()

    fake_next = FakeSession(scalar_results=[run], rows_pages=[[e3]])
    next_page = await FlightRecorderService(fake_next).list_events(
        str(RUN_ID), str(PROJECT_A), limit=2, cursor=page['next_cursor'],
    )
    assert [item['event_id'] for item in next_page['items']] == [str(e3.id)]
    assert next_page['next_cursor'] is None
    next_sql = _sql(fake_next.statements[1])
    assert 'afr.events.received_at >' in next_sql
    assert 'afr.events.producer_id >' in next_sql
    assert 'afr.events.producer_seq >' in next_sql
    assert 'afr.events.id >' in next_sql
    assert (
        'ORDER BY afr.events.received_at ASC, afr.events.producer_id ASC, '
        'afr.events.producer_seq ASC, afr.events.id ASC'
    ) in next_sql

    bad_seq_cursor = encode_cursor(
        'afr.events', str(PROJECT_A), {'run_id': str(RUN_ID)},
        [t0.isoformat(), 'producer-1', 'not-an-int', str(e2.id)],
    )
    fake_bad = FakeSession(scalar_results=[run])
    with pytest.raises(HTTPException) as excinfo:
        await FlightRecorderService(fake_bad).list_events(
            str(RUN_ID), str(PROJECT_A), limit=2, cursor=bad_seq_cursor,
        )
    assert excinfo.value.status_code == 400
    assert len(fake_bad.statements) == 1

    other_run = _run(OTHER_RUN_ID, t0)
    fake_other = FakeSession(scalar_results=[other_run])
    with pytest.raises(HTTPException) as exc:
        await FlightRecorderService(fake_other).list_events(
            str(OTHER_RUN_ID), str(PROJECT_A), limit=2,
            cursor=page['next_cursor'],
        )
    assert exc.value.status_code == 400
    assert len(fake_other.statements) == 1  # only the run lookup ran


@pytest.mark.asyncio
async def test_list_cases_paginates_and_rejects_cross_resource_cursor():
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=1)
    c3 = _case(uuid.UUID('00000000-0000-4000-8000-000000000053'), t1)
    c2 = _case(uuid.UUID('00000000-0000-4000-8000-000000000052'), t0)
    c1 = _case(uuid.UUID('00000000-0000-4000-8000-000000000051'), t0)

    fake = FakeSession(rows_pages=[[c3, c2, c1]])
    page = await FlightRecorderService(fake).list_cases(
        str(PROJECT_A), limit=2,
    )
    assert [item['id'] for item in page['items']] == [str(c3.id), str(c2.id)]
    assert page['next_cursor'] is not None
    assert decode_cursor(
        page['next_cursor'], 'afr.cases', str(PROJECT_A), {}, sort_length=2,
    ) == [t0.isoformat(), str(c2.id)]

    first_sql = _sql(fake.statements[0])
    assert 'ORDER BY afr.cases.created_at DESC, afr.cases.id DESC' in first_sql
    assert 3 in fake.statements[0].compile().params.values()

    fake_next = FakeSession(rows_pages=[[c1]])
    next_page = await FlightRecorderService(fake_next).list_cases(
        str(PROJECT_A), limit=2, cursor=page['next_cursor'],
    )
    assert [item['id'] for item in next_page['items']] == [str(c1.id)]
    assert next_page['next_cursor'] is None
    next_sql = _sql(fake_next.statements[0])
    assert 'afr.cases.created_at <' in next_sql
    assert 'afr.cases.id <' in next_sql

    runs_cursor = encode_cursor(
        'afr.runs', str(PROJECT_A), {}, [t0.isoformat(), str(c2.id)],
    )
    fake_cross = FakeSession()
    with pytest.raises(HTTPException) as exc:
        await FlightRecorderService(fake_cross).list_cases(
            str(PROJECT_A), limit=2, cursor=runs_cursor,
        )
    assert exc.value.status_code == 400
    assert fake_cross.statements == []


@pytest.mark.asyncio
async def test_list_cases_rejects_expired_cursor(monkeypatch):
    expired = encode_cursor(
        'afr.cases', str(PROJECT_A), {},
        ['2026-01-01T00:00:00+00:00', str(uuid.uuid4())],
        now=1000.0, ttl_seconds=60,
    )
    monkeypatch.setattr(paging, 'time', SimpleNamespace(time=lambda: 2000.0))
    fake = FakeSession()
    with pytest.raises(HTTPException) as exc:
        await FlightRecorderService(fake).list_cases(
            str(PROJECT_A), limit=2, cursor=expired,
        )
    assert exc.value.status_code == 400
    assert fake.statements == []


@pytest.mark.asyncio
async def test_list_projects_endpoint_paginates_with_cursor():
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=1)
    p3 = _project(uuid.UUID('00000000-0000-4000-8000-000000000063'), t1)
    p2 = _project(uuid.UUID('00000000-0000-4000-8000-000000000062'), t0)
    p1 = _project(uuid.UUID('00000000-0000-4000-8000-000000000061'), t0)

    fake = FakeSession(rows_pages=[[p3, p2, p1]])
    async with _db_override(fake), AsyncClient(
        transport=ASGITransport(app=app), base_url='http://test',
    ) as client:
        res = await client.get('/api/v1/projects?limit=2', headers=AUTH_VIEWER)
    assert res.status_code == 200
    body = res.json()
    assert [item['id'] for item in body['items']] == [str(p3.id), str(p2.id)]
    assert body['next_cursor'] is not None
    assert decode_cursor(
        body['next_cursor'], 'foundation.projects', TEST_ORG_ID, {},
        sort_length=2,
    ) == [t0.isoformat(), str(p2.id)]
    assert fake.executions[0][1] == {'oid': TEST_ORG_ID}
    first_sql = _sql(fake.statements[0])
    assert 'ORDER BY core.projects.created_at DESC, core.projects.id DESC' in first_sql
    assert 3 in fake.statements[0].compile().params.values()

    fake_next = FakeSession(rows_pages=[[p1]])
    async with _db_override(fake_next), AsyncClient(
        transport=ASGITransport(app=app), base_url='http://test',
    ) as client:
        next_res = await client.get(
            '/api/v1/projects', params={'limit': 2, 'cursor': body['next_cursor']},
            headers=AUTH_VIEWER,
        )
    assert next_res.status_code == 200
    next_body = next_res.json()
    assert [item['id'] for item in next_body['items']] == [str(p1.id)]
    assert next_body['next_cursor'] is None
    next_sql = _sql(fake_next.statements[0])
    assert 'core.projects.created_at <' in next_sql
    assert 'core.projects.id <' in next_sql


@pytest.mark.asyncio
async def test_list_projects_endpoint_rejects_invalid_cursor_problem():
    fake = FakeSession()
    cross_org = encode_cursor(
        'foundation.projects', '00000000-0000-4000-8000-000000000999', {},
        ['2026-01-01T00:00:00+00:00', str(uuid.uuid4())],
    )
    async with _db_override(fake), AsyncClient(
        transport=ASGITransport(app=app), base_url='http://test',
    ) as client:
        bad = await client.get(
            '/api/v1/projects', params={'cursor': 'not-a-cursor'},
            headers=AUTH_VIEWER,
        )
        wrong_scope = await client.get(
            '/api/v1/projects', params={'cursor': cross_org},
            headers=AUTH_VIEWER,
        )
    for res in (bad, wrong_scope):
        assert res.status_code == 400
        assert res.json()['code'] == 'invalid'
        assert res.headers['content-type'].startswith('application/problem+json')
    assert fake.statements == []
    assert len(fake.executions) == 2  # only RLS context setup ran
