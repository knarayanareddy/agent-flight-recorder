"""HMAC-authenticated opaque cursor pagination helpers.

Cursors follow docs/06_Protocol_and_Transactions.md: opaque JSON carrying the
resource, scope (project or organization), filters digest, sort tuple and a
15-minute expiry, signed with HMAC-SHA256. Any malformed, tampered, expired or
cross-scope/cross-filter reuse returns HTTP 400 ``invalid``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Sequence

from fastapi import HTTPException, status

from src.core.config import settings

CURSOR_TTL_SECONDS = 15 * 60
CURSOR_VERSION = 1
MAX_CURSOR_LENGTH = 2048


def invalid_cursor() -> HTTPException:
    """Return the contract error for a malformed, expired or mismatched cursor."""
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={'code': 'invalid', 'message': 'invalid or expired cursor'},
    )


def _secret() -> bytes:
    secret = (
        getattr(settings, 'CURSOR_HMAC_SECRET', '') or settings.JWT_SECRET or ''
    ).strip()
    if not secret:
        raise RuntimeError('cursor HMAC secret is not configured')
    return secret.encode('utf-8')


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
        allow_nan=False,
    ).encode('utf-8')


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _b64decode(value: str) -> bytes:
    padding = '=' * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def filters_digest(filters: Mapping[str, Any] | None) -> str:
    """Return a stable digest of the allowlisted filters for a listing."""
    return hashlib.sha256(_canonical(dict(filters or {}))).hexdigest()


def encode_cursor(
    resource: str,
    scope: str,
    filters: Mapping[str, Any] | None,
    sort_values: Sequence[Any],
    *,
    now: float | None = None,
    ttl_seconds: int = CURSOR_TTL_SECONDS,
) -> str:
    """Sign and encode a cursor for one resource/scope/filter combination."""
    issued_at = time.time() if now is None else float(now)
    payload = {
        'v': CURSOR_VERSION,
        'r': resource,
        'p': str(scope),
        'f': filters_digest(filters),
        's': [str(value) for value in sort_values],
        'e': int(issued_at + ttl_seconds),
    }
    payload_b64 = _b64encode(_canonical(payload))
    signature = hmac.new(
        _secret(), payload_b64.encode('ascii'), hashlib.sha256,
    ).digest()
    return f'v{CURSOR_VERSION}.{payload_b64}.{_b64encode(signature)}'


def decode_cursor(
    cursor: str,
    resource: str,
    scope: str,
    filters: Mapping[str, Any] | None = None,
    *,
    now: float | None = None,
    sort_length: int | None = None,
) -> list[str]:
    """Verify a cursor and return its sort tuple, or raise HTTP 400."""
    if not isinstance(cursor, str) or not cursor or len(cursor) > MAX_CURSOR_LENGTH:
        raise invalid_cursor()
    parts = cursor.split('.')
    if len(parts) != 3 or parts[0] != f'v{CURSOR_VERSION}':
        raise invalid_cursor()
    payload_b64, signature_b64 = parts[1], parts[2]
    try:
        expected = hmac.new(
            _secret(), payload_b64.encode('ascii'), hashlib.sha256,
        ).digest()
        provided = _b64decode(signature_b64)
        if not hmac.compare_digest(expected, provided):
            raise invalid_cursor()
        payload = json.loads(_b64decode(payload_b64).decode('utf-8'))
    except HTTPException:
        raise
    except (binascii.Error, UnicodeError, ValueError, TypeError):
        raise invalid_cursor() from None

    if not isinstance(payload, dict):
        raise invalid_cursor()
    if payload.get('v') != CURSOR_VERSION:
        raise invalid_cursor()
    expires_at = payload.get('e')
    if not isinstance(expires_at, int) or isinstance(expires_at, bool):
        raise invalid_cursor()
    current = time.time() if now is None else float(now)
    if current > expires_at:
        raise invalid_cursor()
    if payload.get('r') != resource:
        raise invalid_cursor()
    if payload.get('p') != str(scope):
        raise invalid_cursor()
    if payload.get('f') != filters_digest(filters):
        raise invalid_cursor()
    sort_values = payload.get('s')
    if (
        not isinstance(sort_values, list)
        or not sort_values
        or not all(isinstance(value, str) for value in sort_values)
    ):
        raise invalid_cursor()
    if sort_length is not None and len(sort_values) != sort_length:
        raise invalid_cursor()
    return sort_values


def parse_cursor_datetime(value: str) -> datetime:
    """Parse an ISO-8601 timestamp from a cursor sort tuple."""
    raw = value.strip()
    if raw.endswith(('Z', 'z')):
        raw = raw[:-1] + '+00:00'
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise invalid_cursor() from exc
    if parsed.tzinfo is None:
        raise invalid_cursor()
    return parsed.astimezone(timezone.utc)


def parse_cursor_uuid(value: str) -> uuid.UUID:
    """Parse a UUID tie-breaker from a cursor sort tuple."""
    try:
        return uuid.UUID(value)
    except (ValueError, TypeError, AttributeError) as exc:
        raise invalid_cursor() from exc


def build_next_cursor(
    rows: Sequence[Any],
    limit: int,
    *,
    resource: str,
    scope: str,
    filters: Mapping[str, Any] | None,
    sort_values: Callable[[Any], Sequence[Any]],
) -> str | None:
    """Build the next cursor from an over-fetched (limit + 1) row list."""
    if len(rows) <= limit or limit < 1:
        return None
    last_row = rows[limit - 1]
    return encode_cursor(resource, scope, filters, sort_values(last_row))
