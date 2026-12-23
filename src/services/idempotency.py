'''Idempotency expiry helpers.

Idempotency records are valid only until their stored expires_at instant. An
expired record must be ignored and removed so the key can be reused safely and
old responses are never replayed forever.
'''

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


def idempotency_expired(expires_at: Any, now: datetime | None = None) -> bool:
    '''Return True when an idempotency record has reached its expiry instant.'''
    if expires_at is None:
        return False
    if isinstance(expires_at, str):
        raw = expires_at.strip()
        if raw.endswith(('Z', 'z')):
            raw = raw[:-1] + '+00:00'
        expires_at = datetime.fromisoformat(raw)
    if getattr(expires_at, 'tzinfo', None) is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return expires_at <= current
