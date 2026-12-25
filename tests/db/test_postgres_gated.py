'''Real-PostgreSQL gated tests for B02 foundation behavior.

Skipped unless AFR_TEST_DATABASE_URL points at a disposable PostgreSQL 16
database. These prove migration application, role/RLS separation, FK checks,
append-only immutability, idempotency scoping, and pooled-context reset on an
actual database -- they are not run in the local checkout (no PostgreSQL
available here; see evidence/tickets/B00-start.md).
'''

import os

import asyncpg
import pytest

MIGRATION_DIR = (
    __import__('pathlib').Path(__file__).resolve().parents[2] / 'database/migrations'
)

DSN = os.environ.get('AFR_TEST_DATABASE_URL')

pytestmark = pytest.mark.skipif(
    not DSN, reason='AFR_TEST_DATABASE_URL not set; real PostgreSQL 16 unavailable'
)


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
        if c == '/' and sql.startswith('/*', i):
            j = sql.find('*/', i + 2)
            if j == -1:
                buf.append(sql[i:])
                i = len(sql)
            else:
                buf.append(sql[i:j + 2])
                i = j + 2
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


@pytest.fixture
async def db():
    conn = await asyncpg.connect(DSN)
    try:
        await conn.execute('DROP SCHEMA IF EXISTS core, afr, skb, evf CASCADE')
        yield conn
    finally:
        await conn.close()


async def _apply(conn, filename):
    sql = (MIGRATION_DIR / filename).read_text()
    for stmt in _split_statements(sql):
        await conn.execute(stmt)


async def _set_session_context(conn, *, organization_id=None, project_id=None):
    if organization_id is not None:
        await conn.execute(
            "SELECT set_config('baseline.organization_id', $1, false)",
            organization_id,
        )
    if project_id is not None:
        await conn.execute(
            "SELECT set_config('baseline.project_id', $1, false)",
            project_id,
        )


@pytest.mark.asyncio
async def test_migrations_apply_on_real_postgres(db):
    await _apply(db, '001_baseline.sql')
    await _apply(db, '002_roles.sql')
    await _apply(db, '003_case_versioning.sql')
    await _apply(db, '004_events_keyset_index.sql')
    tables = await db.fetch("""
        SELECT table_schema, table_name FROM information_schema.tables
        WHERE table_schema IN ('core','afr') ORDER BY 1, 2
    """)
    names = {f'{r["table_schema"]}.{r["table_name"]}' for r in tables}
    for expected in [
        'core.organizations', 'core.users', 'core.projects', 'core.idempotency',
        'core.project_creation_idempotency', 'core.outbox', 'afr.runs',
        'afr.events', 'afr.cases', 'afr.replays',
    ]:
        assert expected in names, f'missing {expected}'
    index_cols = await db.fetch("""
        SELECT a.attname FROM pg_index i
        JOIN pg_class c ON c.oid = i.indexrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord) ON true
        JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
        WHERE n.nspname = 'afr' AND c.relname = 'events_run_keyset'
        ORDER BY k.ord
    """)
    assert [r['attname'] for r in index_cols] == [
        'project_id', 'run_id', 'received_at', 'producer_id', 'producer_seq', 'id',
    ]


@pytest.mark.asyncio
async def test_cross_project_composite_fk_rejected(db):
    await _apply(db, '001_baseline.sql')
    await _apply(db, '002_roles.sql')
    await _apply(db, '003_case_versioning.sql')
    await _apply(db, '004_events_keyset_index.sql')
    await _set_session_context(
        db, organization_id='00000000-0000-4000-8000-000000000001',
    )
    await db.execute(
        "INSERT INTO core.organizations VALUES "
        "('00000000-0000-4000-8000-000000000001','org-a')"
    )
    await db.execute(
        "INSERT INTO core.users VALUES "
        "('00000000-0000-4000-8000-000000000002','issuer','sub')"
    )
    await db.execute(
        "INSERT INTO core.projects VALUES "
        "('00000000-0000-4000-8000-000000000100','00000000-0000-4000-8000-000000000001',"
        "'p-a','metadata_only',false,1,now())"
    )
    await db.execute(
        "INSERT INTO core.projects VALUES "
        "('00000000-0000-4000-8000-000000000200','00000000-0000-4000-8000-000000000001',"
        "'p-b','metadata_only',false,1,now())"
    )
    run_a_id = '00000000-0000-4000-8000-000000000300'
    await _set_session_context(
        db, project_id='00000000-0000-4000-8000-000000000100',
    )
    await db.execute(
        "INSERT INTO afr.runs VALUES "
        "($1,'00000000-0000-4000-8000-000000000100','recording',1,0,'{}','unscored',now())",
        run_a_id,
    )
    # An event for a run in p-a tagged with project p-b must be rejected by the FK.
    await _set_session_context(
        db, project_id='00000000-0000-4000-8000-000000000200',
    )
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await db.execute(
            "INSERT INTO afr.events "
            "(id, project_id, run_id, producer_id, producer_seq, event_type, "
            "observed_at, received_at, payload_sha256, envelope) VALUES "
            "('00000000-0000-4000-8000-000000000400','00000000-0000-4000-8000-000000000200',"
            "$1,'prod',0,'model.requested',now(),now(),'sha','{}')",
            run_a_id,
        )


@pytest.mark.asyncio
async def test_append_only_triggers_deny_update(db):
    await _apply(db, '001_baseline.sql')
    await db.execute(
        "INSERT INTO core.organizations VALUES "
        "('00000000-0000-4000-8000-000000000001','org-a')"
    )
    await db.execute(
        "INSERT INTO core.users VALUES "
        "('00000000-0000-4000-8000-000000000002','issuer','sub')"
    )
    await db.execute(
        "INSERT INTO core.projects VALUES "
        "('00000000-0000-4000-8000-000000000100','00000000-0000-4000-8000-000000000001',"
        "'p-a','metadata_only',false,1,now())"
    )
    run_id = '00000000-0000-4000-8000-000000000300'
    await db.execute(
        "INSERT INTO afr.runs VALUES "
        "($1,'00000000-0000-4000-8000-000000000100','recording',1,0,'{}','unscored',now())",
        run_id,
    )
    event_id = '00000000-0000-4000-8000-000000000400'
    await db.execute(
        "INSERT INTO afr.events "
        "(id, project_id, run_id, producer_id, producer_seq, event_type, "
        "observed_at, received_at, payload_sha256, envelope) VALUES "
        "($1,'00000000-0000-4000-8000-000000000100',$2,'prod',0,'model.requested',"
        "now(),now(),'sha','{}')",
        event_id, run_id,
    )
    # Any UPDATE on afr.events is denied by the append-only immutability trigger.
    with pytest.raises(asyncpg.exceptions.PostgresError):
        await db.execute(
            "UPDATE afr.events SET envelope = '{}' WHERE id = $1", event_id
        )


@pytest.mark.asyncio
async def test_rls_project_scope_filters_rows(db):
    await _apply(db, '001_baseline.sql')
    await _apply(db, '002_roles.sql')
    await _apply(db, '003_case_versioning.sql')
    await _apply(db, '004_events_keyset_index.sql')
    org_id = '00000000-0000-4000-8000-000000000001'
    project_a = '00000000-0000-4000-8000-000000000100'
    project_b = '00000000-0000-4000-8000-000000000200'
    run_a = '00000000-0000-4000-8000-000000000300'
    run_b = '00000000-0000-4000-8000-000000000301'
    async with db.transaction():
        await db.execute(
            "SELECT set_config('baseline.organization_id', $1, true)", org_id,
        )
        await db.execute(
            "INSERT INTO core.organizations VALUES "
            "('00000000-0000-4000-8000-000000000001','org-a')"
        )
        await db.execute(
            "INSERT INTO core.users VALUES "
            "('00000000-0000-4000-8000-000000000002','issuer','sub')"
        )
        await db.execute(
            "INSERT INTO core.projects VALUES "
            "('00000000-0000-4000-8000-000000000100','00000000-0000-4000-8000-000000000001',"
            "'p-a','metadata_only',false,1,now())"
        )
        await db.execute(
            "INSERT INTO core.projects VALUES "
            "('00000000-0000-4000-8000-000000000200','00000000-0000-4000-8000-000000000001',"
            "'p-b','metadata_only',false,1,now())"
        )
        await db.execute(
            "SELECT set_config('baseline.project_id', $1, true)", project_a,
        )
        await db.execute(
            "INSERT INTO afr.runs VALUES "
            "($1,'00000000-0000-4000-8000-000000000100','recording',1,0,'{}','unscored',now())",
            run_a,
        )
        await db.execute(
            "SELECT set_config('baseline.project_id', $1, true)", project_b,
        )
        await db.execute(
            "INSERT INTO afr.runs VALUES "
            "($1,'00000000-0000-4000-8000-000000000200','recording',1,0,'{}','unscored',now())",
            run_b,
        )
    # On a superuser DSN, switch to the runtime role so RLS applies; table owners
    # are already subject to FORCE RLS. Runtime app roles must never bypass RLS.
    bypasses_rls = await db.fetchval(
        "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
    )
    if bypasses_rls:
        await db.execute('SET ROLE baseline_app')
    async with db.transaction():
        await db.execute(
            "SELECT set_config('baseline.project_id', $1, true)", project_a,
        )
        rows = await db.fetch('SELECT id FROM afr.runs')
    assert {str(r['id']) for r in rows} == {
        run_a
    }, 'RLS must hide rows from other projects'
    async with db.transaction():
        await db.execute(
            "SELECT set_config('baseline.project_id', $1, true)",
            '00000000-0000-4000-8000-000000000999',
        )
        assert await db.fetch('SELECT id FROM afr.runs') == [], (
            'RLS must hide rows for a wrong project context'
        )
    assert await db.fetch('SELECT id FROM afr.runs') == [], (
        'RLS must hide rows when no project context is set'
    )


@pytest.mark.asyncio
async def test_pooled_project_context_resets_after_transaction(db):
    await _apply(db, '001_baseline.sql')
    async with db.transaction():
        await db.execute("SELECT set_config('baseline.project_id','00000000-0000-4000-8000-000000000100',true)")
        assert await db.fetchval("SELECT current_setting('baseline.project_id', true)")
    # session-local config must not leak past transaction end (pooled connection reuse safety)
    remaining = await db.fetchval("SELECT current_setting('baseline.project_id', true)")
    assert remaining in (None, ''), f'context leaked after transaction: {remaining!r}'


@pytest.mark.asyncio
async def test_idempotency_scoped_uniqueness(db):
    await _apply(db, '001_baseline.sql')
    await db.execute(
        "INSERT INTO core.organizations VALUES "
        "('00000000-0000-4000-8000-000000000001','org-a')"
    )
    await db.execute(
        "INSERT INTO core.users VALUES "
        "('00000000-0000-4000-8000-000000000002','issuer','sub')"
    )
    await db.execute(
        "INSERT INTO core.projects VALUES "
        "('00000000-0000-4000-8000-000000000100','00000000-0000-4000-8000-000000000001',"
        "'p-a','metadata_only',false,1,now())"
    )
    key = '00000000-0000-4000-8000-000000000500'
    await db.execute(
        "INSERT INTO core.idempotency "
        "(project_id, actor_id, route, key, request_sha256, response_status, "
        "response_body, expires_at) VALUES "
        "('00000000-0000-4000-8000-000000000100','00000000-0000-4000-8000-000000000002',"
        "'afr_ingest_events',$1,'sha',201,'{}',now() + interval '24 hours')",
        key,
    )
    # Same scoped key collides: unique PK on (project_id, actor_id, route, key).
    with pytest.raises(asyncpg.UniqueViolationError):
        await db.execute(
            "INSERT INTO core.idempotency "
            "(project_id, actor_id, route, key, request_sha256, response_status, "
            "response_body, expires_at) VALUES "
            "('00000000-0000-4000-8000-000000000100','00000000-0000-4000-8000-000000000002',"
            "'afr_ingest_events',$1,'sha',200,'{}',now() + interval '24 hours')",
            key,
        )
    # Another project reusing the actor/key is a distinct scope (no cross-project leak).
    await db.execute(
        "INSERT INTO core.projects VALUES "
        "('00000000-0000-4000-8000-000000000200','00000000-0000-4000-8000-000000000001',"
        "'p-b','metadata_only',false,1,now())"
    )
    await db.execute(
        "INSERT INTO core.idempotency "
        "(project_id, actor_id, route, key, request_sha256, response_status, "
        "response_body, expires_at) VALUES "
        "('00000000-0000-4000-8000-000000000200','00000000-0000-4000-8000-000000000002',"
        "'afr_ingest_events',$1,'sha',201,'{}',now() + interval '24 hours')",
        key,
    )
    # Project-creation idempotency has no project_id and is keyed by organization.
    await db.execute(
        "INSERT INTO core.project_creation_idempotency "
        "(organization_id, actor_id, route, key, request_sha256, response_status, "
        "response_body, expires_at) VALUES "
        "('00000000-0000-4000-8000-000000000001','00000000-0000-4000-8000-000000000002',"
        "'foundation_create_project',$1,'sha',201,'{}',now() + interval '24 hours')",
        key,
    )
