'''Real-PostgreSQL gated tests for the 2026-12 AFR improvements.

Covers: idempotency expiry, case versioning, replay suite queueing, portable
bundle export, artifact deletion/audit, expired upload cleanup and quotas.

Skipped unless AFR_TEST_DATABASE_URL points at a disposable PostgreSQL database.
'''

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path

import asyncpg
import pytest
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.client.case_runner import evaluate_bundle
from src.core import config as _cfg
from src.models.afr import Replay
from src.models.foundation import AuditEvent, Idempotency, Job, Outbox, Upload
from src.services.afr import (
    FlightRecorderService,
    deterministic_capture_policy_id,
    sha256_hex,
)
from src.services.artifact import ArtifactService, FilesystemArtifactStore

DSN = os.environ.get('AFR_TEST_DATABASE_URL')
pytestmark = pytest.mark.skipif(
    not DSN, reason='AFR_TEST_DATABASE_URL not set; real PostgreSQL 16 unavailable'
)

ASYNC_DSN = None
if DSN:
    ASYNC_DSN = DSN
    if ASYNC_DSN.startswith('postgresql://'):
        ASYNC_DSN = 'postgresql+asyncpg://' + ASYNC_DSN[len('postgresql://'):]

ROOT = Path(__file__).resolve().parents[2]
MIGRATION_DIR = ROOT / 'database/migrations'

ORG_ID = uuid.UUID('00000000-0000-4000-8000-000000000000')
USER_ID = uuid.UUID('00000000-0000-4000-8000-000000000001')
PROJECT_ID = uuid.UUID('00000000-0000-4000-8000-000000000100')
RUN_ID = uuid.UUID('00000000-0000-4000-8000-000000000300')


def _split_statements(sql: str):
    statements, buf, in_dollar, tag = [], [], False, ''
    i = 0
    while i < len(sql):
        c = sql[i]
        if in_dollar:
            if sql.startswith(tag, i):
                buf.append(tag)
                i += len(tag)
                in_dollar = False
                tag = ''
                continue
            buf.append(c)
            i += 1
            continue
        if c == '-' and sql.startswith('--', i):
            j = sql.find('\n', i)
            if j == -1:
                buf.append(sql[i:])
                i = len(sql)
            else:
                buf.append(sql[i:j + 1])
                i = j + 1
            continue
        if c in ("'", '"'):
            quote = c
            j = i + 1
            while j < len(sql):
                if sql[j] == quote:
                    if j + 1 < len(sql) and sql[j + 1] == quote:
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            buf.append(sql[i:j])
            i = j
            continue
        if c == '$':
            j = i + 1
            while j < len(sql) and (sql[j].isalnum() or sql[j] == '_'):
                j += 1
            if j < len(sql) and sql[j] == '$':
                tag = sql[i:j + 1]
                in_dollar = True
                buf.append(tag)
                i = j + 1
                continue
            buf.append(c)
        elif c == ';':
            stmt = ''.join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf = []
        else:
            buf.append(c)
        i += 1
    tail = ''.join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


async def _apply(conn, filename: str) -> None:
    sql = (MIGRATION_DIR / filename).read_text()
    for stmt in _split_statements(sql):
        await conn.execute(stmt)


@pytest.fixture
async def pg(tmp_path):
    conn = await asyncpg.connect(DSN)
    try:
        await conn.execute('DROP SCHEMA IF EXISTS core, afr, skb, evf CASCADE')
        for name in (
            '001_baseline.sql', '002_roles.sql', '003_case_versioning.sql',
            '004_events_keyset_index.sql',
        ):
            await _apply(conn, name)
        await conn.execute("SELECT set_config('baseline.organization_id', $1, false)", str(ORG_ID))
        await conn.execute(
            "INSERT INTO core.organizations (id, name) VALUES ($1, 'org-a')", ORG_ID
        )
        await conn.execute(
            "INSERT INTO core.users (id, issuer, subject) VALUES ($1, 'idp', 'sub-1')", USER_ID
        )
        await conn.execute(
            "INSERT INTO core.memberships (organization_id, user_id, org_role) "
            "VALUES ($1, $2, 'admin')", ORG_ID, USER_ID,
        )
        await conn.execute(
            "INSERT INTO core.projects (id, organization_id, name) "
            "VALUES ($1, $2, 'p-a')", PROJECT_ID, ORG_ID,
        )
        await conn.execute(
            "SELECT set_config('baseline.project_id', $1, false)", str(PROJECT_ID)
        )
        await conn.execute(
            "INSERT INTO core.project_roles (project_id, user_id, role) "
            "VALUES ($1, $2, 'maintainer')", PROJECT_ID, USER_ID,
        )
        yield conn, tmp_path
    finally:
        await conn.close()


@pytest.fixture
async def session(pg):
    _cfg.settings.DATABASE_URL = ASYNC_DSN
    engine = create_async_engine(ASYNC_DSN, echo=False, future=True)
    factory = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False,
        autocommit=False, autoflush=False,
    )
    async with factory() as s:
        yield s
    await engine.dispose()


async def _set_ctx(s: AsyncSession) -> None:
    await s.execute(
        text("SELECT set_config('baseline.organization_id', :oid, true)"),
        {'oid': str(ORG_ID)},
    )
    await s.execute(
        text("SELECT set_config('baseline.project_id', :pid, true)"),
        {'pid': str(PROJECT_ID)},
    )


async def _insert_artifact(conn, artifact_id: uuid.UUID, root: Path, state: str = 'ready') -> None:
    data = json.dumps({
        'schema_version': 'afr-recording/1',
        'final_output': {'ok': True, 'score': 1.0},
        'final_state': {'balance': 0},
        'tool_results': [{'tool': 'search'}],
    }).encode('utf-8')
    root.mkdir(parents=True, exist_ok=True)
    (root / f'{artifact_id}.bin').write_bytes(data)
    sha = __import__('hashlib').sha256(data).hexdigest()
    await conn.execute(
        "INSERT INTO core.artifacts (id, project_id, sha256, byte_size, media_type, "
        "classification, state, storage_key) VALUES ($1,$2,$3,$4,'application/json',"
        "'synthetic',$5,$6)",
        artifact_id, PROJECT_ID, sha, len(data), state, str(artifact_id),
    )


async def _seed_run(conn) -> None:
    await conn.execute(
        "INSERT INTO afr.runs (id, project_id, state, revision, event_count, "
        "completeness, verified_outcome) VALUES ($1,$2,'recording',1,0,'{}','unscored')",
        RUN_ID, PROJECT_ID,
    )


async def _case_body(run_revision: int, fixture_ids: list[uuid.UUID], name='case') -> dict:
    return {
        'run_id': str(RUN_ID), 'run_revision': run_revision, 'name': name,
        'mode': 'recorded',
        'checks': [{'kind': 'json_equals', 'path': '/ok', 'expected': True}],
        'fixture_artifact_ids': [str(f) for f in fixture_ids],
    }


async def _ingest_two_events(svc: FlightRecorderService) -> None:
    policy = deterministic_capture_policy_id(str(PROJECT_ID))
    base = {
        'schema_version': 'afr-event/1', 'run_id': str(RUN_ID),
        'producer_id': 'producer', 'observed_at': '2026-12-23T10:00:00Z',
        'capture_policy_id': policy,
    }
    events = [
        {**base, 'event_id': str(uuid.uuid4()), 'producer_seq': 0,
         'event_type': 'run.started', 'payload': {}},
        {**base, 'event_id': str(uuid.uuid4()), 'producer_seq': 1,
         'event_type': 'run.finished', 'payload': {'outcome': 'success'}},
    ]
    await svc.ingest_batch(str(PROJECT_ID), str(USER_ID), str(uuid.uuid4()), {'events': events})


@pytest.mark.asyncio
async def test_idempotency_expired_rows_are_ignored_and_deleted(pg, session):
    conn, _root = pg
    key = uuid.uuid4()
    await conn.execute(
        "INSERT INTO core.idempotency (project_id, actor_id, route, key, request_sha256, "
        "response_status, response_body, expires_at) VALUES "
        "($1,$2,'afr_create_case',$3,'sha',201,'{}', now() - interval '1 hour')",
        PROJECT_ID, USER_ID, key,
    )
    await _set_ctx(session)
    svc = FlightRecorderService(session)
    row = await svc._fetch_idempotency('afr_create_case', PROJECT_ID, USER_ID, key)
    assert row is None
    remaining = await session.scalar(select(Idempotency).where(Idempotency.key == key))
    assert remaining is None


@pytest.mark.asyncio
async def test_case_versioning_and_idempotency(pg, session):
    conn, root = pg
    await _seed_run(conn)
    artifact_id = uuid.uuid4()
    await _insert_artifact(conn, artifact_id, root)
    svc = FlightRecorderService(session, artifact_store=FilesystemArtifactStore(root))
    key1 = uuid.uuid4()
    key2 = uuid.uuid4()
    body1 = await _case_body(1, [artifact_id], 'case v1')
    await _set_ctx(session)
    case1 = await svc.create_case(str(PROJECT_ID), str(USER_ID), str(key1), body1)
    assert case1['version'] == 1
    assert case1['family_id'] == case1['id']
    assert case1['parent_case_id'] is None

    body2 = await _case_body(1, [artifact_id], 'case v2')
    body2['checks'] = [{'kind': 'json_contains', 'path': '/score', 'expected': 1.0}]
    await _set_ctx(session)
    case2 = await svc.revise_case(
        str(PROJECT_ID), case1['id'], str(USER_ID), str(key2), body2,
    )
    assert case2['version'] == 2
    assert case2['family_id'] == case1['family_id']
    assert case2['parent_case_id'] == case1['id']
    assert case2['manifest_sha256'] != case1['manifest_sha256']

    await _set_ctx(session)
    with pytest.raises(HTTPException) as excinfo:
        await svc.revise_case(
            str(PROJECT_ID), case1['id'], str(USER_ID), str(uuid.uuid4()), body2,
        )
    assert excinfo.value.status_code == 409

    await _set_ctx(session)
    retried = await svc.revise_case(
        str(PROJECT_ID), case1['id'], str(USER_ID), str(key2), body2,
    )
    assert retried['id'] == case2['id']


@pytest.mark.asyncio
async def test_replay_suite_bundle_export_and_compute(pg, session):
    conn, root = pg
    artifact_id = uuid.uuid4()
    await _insert_artifact(conn, artifact_id, root)
    store = FilesystemArtifactStore(root)
    svc = FlightRecorderService(session, artifact_store=store)
    await _set_ctx(session)
    await _ingest_two_events(svc)
    await _set_ctx(session)
    event_page = await svc.list_events(str(RUN_ID), str(PROJECT_ID), limit=1)
    assert [item['event_type'] for item in event_page['items']] == ['run.started']
    assert event_page['next_cursor'] is not None
    await _set_ctx(session)
    event_next = await svc.list_events(
        str(RUN_ID), str(PROJECT_ID), limit=1,
        cursor=event_page['next_cursor'],
    )
    assert [item['event_type'] for item in event_next['items']] == ['run.finished']
    assert event_next['next_cursor'] is None

    body = await _case_body(1, [artifact_id], 'suite case')
    body['checks'] = [
        {'kind': 'json_equals', 'path': '/ok', 'expected': True},
        {'kind': 'numeric_tolerance', 'path': '/score', 'expected': 1.0, 'tolerance': 0.1},
        {'kind': 'tool_called', 'path': '', 'expected': 'search'},
        {'kind': 'event_sequence', 'path': '', 'expected': ['run.started', 'run.finished']},
        {'kind': 'token_budget', 'path': '', 'expected': 100},
    ]
    await _set_ctx(session)
    case = await svc.create_case(str(PROJECT_ID), str(USER_ID), str(uuid.uuid4()), body)

    previous_quota = _cfg.settings.REPLAY_DAILY_QUOTA
    _cfg.settings.REPLAY_DAILY_QUOTA = 0
    try:
        await _set_ctx(session)
        with pytest.raises(HTTPException) as excinfo:
            await svc.create_replay_suite(
                str(PROJECT_ID), str(USER_ID), str(uuid.uuid4()),
                {'case_ids': [], 'maximum_seconds': 30},
            )
        assert excinfo.value.status_code == 429
    finally:
        _cfg.settings.REPLAY_DAILY_QUOTA = previous_quota

    suite_key = uuid.uuid4()
    await _set_ctx(session)
    batch = await svc.create_replay_suite(
        str(PROJECT_ID), str(USER_ID), str(suite_key),
        {'case_ids': [case['id']], 'maximum_seconds': 30},
    )
    assert batch['case_count'] == 1
    assert len(batch['jobs']) == 1
    await _set_ctx(session)
    replay_batch = await svc.create_replay_suite(
        str(PROJECT_ID), str(USER_ID), str(suite_key),
        {'case_ids': [case['id']], 'maximum_seconds': 30},
    )
    assert replay_batch == batch
    await _set_ctx(session)
    with pytest.raises(HTTPException) as excinfo:
        await svc.create_replay_suite(
            str(PROJECT_ID), str(USER_ID), str(suite_key),
            {'case_ids': [case['id']], 'maximum_seconds': 60},
        )
    assert excinfo.value.status_code == 409

    await _set_ctx(session)
    jobs = list((await session.scalars(select(Job).where(Job.kind == 'afr.replay'))).all())
    assert len(jobs) == 1
    assert jobs[0].state == 'queued'
    outbox = list((await session.scalars(select(Outbox))).all())
    assert any(row.kind == 'afr.replay.requested' for row in outbox)
    replay_rows = list((await session.scalars(select(Replay))).all())
    assert len(replay_rows) == 1
    replay_id = replay_rows[0].id

    await _set_ctx(session)
    bundle = await svc.export_case_bundle(case['id'], str(PROJECT_ID))
    assert bundle['schema_version'] == 'afr-case-bundle/1'
    assert len(bundle['events']) == 2
    assert bundle['recording']['final_output']['ok'] is True
    result = evaluate_bundle(bundle)
    assert result['state'] == 'pass', result

    await _set_ctx(session)
    computed = await svc.compute_replay_result(replay_id)
    assert computed['state'] == 'pass', computed
    assert all(check['outcome'] == 'pass' for check in computed['checks'])

    await _set_ctx(session)
    single = await svc.create_replay(
        str(PROJECT_ID), str(USER_ID), str(uuid.uuid4()),
        {'case_id': case['id'], 'case_version': 1,
         'mode': 'recorded', 'maximum_seconds': 30},
    )
    assert single['state'] == 'queued'
    await _set_ctx(session)
    jobs_after = list((await session.scalars(select(Job).where(Job.kind == 'afr.replay'))).all())
    assert len(jobs_after) == 2


@pytest.mark.asyncio
async def test_project_creation_conflict_after_integrity_error(pg, session):
    conn, _root = pg
    key = uuid.uuid4()
    await conn.execute(
        "INSERT INTO core.project_creation_idempotency (organization_id, actor_id, route, "
        "key, request_sha256, response_status, response_body, expires_at) VALUES "
        "($1,$2,'foundation_create_project',$3,'different-sha',201,$4::jsonb,"
        " now() + interval '1 day')",
        ORG_ID, USER_ID, key,
        json.dumps({
            'project_id': str(uuid.uuid4()), 'name': 'existing',
            'content_capture': 'metadata_only', 'external_transfer': False,
        }),
    )
    svc = FlightRecorderService(session)
    await _set_ctx(session)
    with pytest.raises(HTTPException) as excinfo:
        await svc.create_project(
            str(ORG_ID), str(USER_ID), str(key), 'different name',
        )
    assert excinfo.value.status_code == 409


@pytest.mark.asyncio
async def test_event_quota_artifact_delete_and_upload_cleanup(pg, session):
    conn, root = pg
    store = FilesystemArtifactStore(root)
    svc = FlightRecorderService(session, artifact_store=store)
    artifact_svc = ArtifactService(session, store)

    previous_events = _cfg.settings.EVENT_DAILY_QUOTA
    _cfg.settings.EVENT_DAILY_QUOTA = 1
    try:
        await _set_ctx(session)
        with pytest.raises(HTTPException) as excinfo:
            await _ingest_two_events(svc)
        assert excinfo.value.status_code == 429
    finally:
        _cfg.settings.EVENT_DAILY_QUOTA = previous_events

    artifact_id = uuid.uuid4()
    await _insert_artifact(conn, artifact_id, root)
    previous_bytes = _cfg.settings.PROJECT_DAILY_ARTIFACT_BYTES_QUOTA
    _cfg.settings.PROJECT_DAILY_ARTIFACT_BYTES_QUOTA = 1
    try:
        await _set_ctx(session)
        with pytest.raises(HTTPException) as excinfo:
            await artifact_svc.create_upload(
                str(PROJECT_ID), str(USER_ID), str(uuid.uuid4()),
                'x.json', 'application/json', 5, 'a' * 64, 'synthetic',
            )
        assert excinfo.value.status_code == 429
    finally:
        _cfg.settings.PROJECT_DAILY_ARTIFACT_BYTES_QUOTA = previous_bytes
    await session.rollback()

    delete_key = uuid.uuid4()
    await _set_ctx(session)
    deleted = await artifact_svc.delete_artifact(
        str(PROJECT_ID), str(USER_ID), str(delete_key), str(artifact_id),
    )
    assert deleted['status'] == 'deleted'
    assert not (root / f'{artifact_id}.bin').exists()
    await _set_ctx(session)
    audit_rows = list((await session.scalars(select(AuditEvent))).all())
    assert any(row.action == 'artifact.delete' for row in audit_rows)
    await _set_ctx(session)
    retried = await artifact_svc.delete_artifact(
        str(PROJECT_ID), str(USER_ID), str(delete_key), str(artifact_id),
    )
    assert retried == deleted

    pending_artifact = uuid.uuid4()
    upload_id = uuid.uuid4()
    data = b'expired-upload'
    (root / f'{pending_artifact}.bin').write_bytes(data)
    await conn.execute(
        "INSERT INTO core.artifacts (id, project_id, sha256, byte_size, media_type, "
        "classification, state, storage_key, expires_at) VALUES ($1,$2,$3,$4,"
        "'application/json','synthetic','pending',$5, now() - interval '1 hour')",
        pending_artifact, PROJECT_ID, __import__('hashlib').sha256(data).hexdigest(),
        len(data), f'uploads/{upload_id}',
    )
    await conn.execute(
        "INSERT INTO core.uploads (id, project_id, artifact_id, expected_size, "
        "expected_sha256, expires_at) VALUES ($1,$2,$3,$4,$5, now() - interval '1 hour')",
        upload_id, PROJECT_ID, pending_artifact, len(data),
        __import__('hashlib').sha256(data).hexdigest(),
    )
    await _set_ctx(session)
    purged = await artifact_svc.cleanup_expired_uploads(str(PROJECT_ID))
    assert purged == 1
    assert not (root / f'{pending_artifact}.bin').exists()
    await _set_ctx(session)
    upload_row = await session.scalar(select(Upload).where(Upload.id == upload_id))
    assert upload_row.finalized_at is not None
    artifact_row = await conn.fetchrow(
        'SELECT state FROM core.artifacts WHERE id = $1', pending_artifact,
    )
    assert artifact_row['state'] == 'deleted'
    # Keep sha256_hex import exercised for manifest helper compatibility.
    assert len(sha256_hex({})) == 64
