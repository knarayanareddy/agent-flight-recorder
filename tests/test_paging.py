'''Unit tests for HMAC-authenticated cursor pagination and DSN file loading.'''

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from src.core.config import Settings, settings
from src.core.paging import (
    build_next_cursor,
    decode_cursor,
    encode_cursor,
    filters_digest,
    parse_cursor_datetime,
    parse_cursor_uuid,
)


def _invalid(callable_):
    with pytest.raises(HTTPException) as exc:
        callable_()
    assert exc.value.status_code == 400
    assert exc.value.detail == {'code': 'invalid', 'message': 'invalid or expired cursor'}


def test_cursor_roundtrip_and_opaque():
    cursor = encode_cursor(
        'afr.runs', 'project-1', {}, ['2026-01-01T00:00:00+00:00', 'abc'],
        now=1000.0,
    )
    assert cursor.startswith('v1.')
    assert '2026-01-01' not in cursor
    assert 'project-1' not in cursor
    assert decode_cursor(
        cursor, 'afr.runs', 'project-1', {}, now=1001.0, sort_length=2,
    ) == ['2026-01-01T00:00:00+00:00', 'abc']


def test_cursor_rejects_tampering():
    cursor = encode_cursor(
        'afr.runs', 'project-1', {}, ['2026-01-01T00:00:00+00:00', 'abc'],
        now=1000.0,
    )
    version, payload, signature = cursor.split('.')
    tampered_payload = payload[:-2] + ('AA' if not payload.endswith('AA') else 'BB')
    tampered_signature = signature[:-2] + ('AA' if not signature.endswith('AA') else 'BB')
    for bad in (
        f'{version}.{tampered_payload}.{signature}',
        f'{version}.{payload}.{tampered_signature}',
        f'v1.{payload}',
        'not-a-cursor',
        '',
        '.' * 3,
    ):
        _invalid(lambda bad=bad: decode_cursor(
            bad, 'afr.runs', 'project-1', {}, now=1000.0, sort_length=2,
        ))


def test_cursor_rejects_expiry_and_wrong_binding():
    cursor = encode_cursor(
        'afr.runs', 'project-1', {'state': 'recording'},
        ['2026-01-01T00:00:00+00:00', 'abc'], now=1000.0, ttl_seconds=900,
    )
    assert decode_cursor(
        cursor, 'afr.runs', 'project-1', {'state': 'recording'}, now=1900.0,
    )
    _invalid(lambda: decode_cursor(
        cursor, 'afr.runs', 'project-1', {'state': 'recording'}, now=1901.0,
    ))
    _invalid(lambda: decode_cursor(
        cursor, 'afr.events', 'project-1', {'state': 'recording'}, now=1000.0,
    ))
    _invalid(lambda: decode_cursor(
        cursor, 'afr.runs', 'project-2', {'state': 'recording'}, now=1000.0,
    ))
    _invalid(lambda: decode_cursor(
        cursor, 'afr.runs', 'project-1', {'state': 'completed'}, now=1000.0,
    ))
    _invalid(lambda: decode_cursor(
        cursor, 'afr.runs', 'project-1', {'state': 'recording'}, now=1000.0,
        sort_length=3,
    ))


def test_cursor_rejects_overlong_and_bad_sort_values():
    long_cursor = encode_cursor(
        'afr.runs', 'project-1', {}, ['x' * 2100, 'abc'], now=1000.0,
    )
    _invalid(lambda: decode_cursor(long_cursor, 'afr.runs', 'project-1', {}, now=1000.0))
    cursor = encode_cursor('afr.runs', 'project-1', {}, ['2026-01-01', 'abc'], now=1000.0)
    _invalid(lambda: parse_cursor_datetime('2026-01-01T00:00:00'))
    _invalid(lambda: parse_cursor_uuid('not-a-uuid'))
    assert parse_cursor_datetime('2026-01-01T00:00:00Z').utcoffset().total_seconds() == 0
    assert str(parse_cursor_uuid('00000000-0000-4000-8000-000000000001')) == (
        '00000000-0000-4000-8000-000000000001'
    )
    assert filters_digest({'b': 2, 'a': 1}) == filters_digest({'a': 1, 'b': 2})
    assert cursor.startswith('v1.')


def test_build_next_cursor_uses_last_returned_row(monkeypatch):
    monkeypatch.setattr(settings, 'CURSOR_HMAC_SECRET', 'test-cursor-secret')
    rows = ['r1', 'r2', 'r3']
    next_cursor = build_next_cursor(
        rows, 2, resource='afr.runs', scope='project-1', filters={},
        sort_values=lambda row: ['2026-01-01T00:00:00+00:00', row],
    )
    assert next_cursor is not None
    values = decode_cursor(
        next_cursor, 'afr.runs', 'project-1', {}, sort_length=2,
    )
    assert values[1] == 'r2'
    assert build_next_cursor(
        ['r1', 'r2'], 2, resource='afr.runs', scope='project-1', filters={},
        sort_values=lambda row: ['2026-01-01T00:00:00+00:00', row],
    ) is None


def test_settings_loads_dsn_from_secret_file(tmp_path):
    dsn_file = tmp_path / 'app_db_dsn'
    dsn_file.write_text('postgresql://app_user:secret@db:5432/baseline\n', encoding='utf-8')
    loaded = Settings(
        _env_file=None, DATABASE_URL='', DATABASE_DSN_FILE=str(dsn_file),
    )
    assert loaded.DATABASE_URL == (
        'postgresql+asyncpg://app_user:secret@db:5432/baseline'
    )


def test_settings_fails_closed_when_dsn_file_missing(tmp_path):
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None, DATABASE_URL='',
            DATABASE_DSN_FILE=str(tmp_path / 'missing'),
        )
