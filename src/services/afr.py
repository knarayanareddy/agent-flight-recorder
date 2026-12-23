'''Agent Flight Recorder domain service.

Real, database-backed implementation of the AFR contract:
metadata-first event ingestion (atomic, idempotent, conflict-aware), run
materialization with explicit completeness, immutable regression cases, and
recorded-output replay dispatched through the transactional outbox.

Never imports reference/oracles.py; implements baseline-json/1 canonicalization
and RFC 6901 JSON Pointer resolution locally.
'''

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.paging import (
    build_next_cursor,
    decode_cursor,
    invalid_cursor,
    parse_cursor_datetime,
    parse_cursor_uuid,
)
from src.models.afr import Case, Event, Replay, Run
from src.models.foundation import (
    Artifact,
    Idempotency,
    Job,
    Outbox,
    Project,
    ProjectCreationIdempotency,
)
from src.core.config import settings
from src.core.security import redact_metadata
from src.services.idempotency import idempotency_expired

CAPTURE_POLICY = 'metadata_only:v1'
ALLOWED_EVENT_TYPES = {
    'run.started', 'run.finished', 'model.requested', 'model.responded',
    'tool.requested', 'tool.responded', 'tool.failed',
    'capture.dropped', 'approval.decided',
}
ALLOWED_CHECK_KINDS = {
    'json_equals', 'forbidden_tool', 'mock_state_equals',
    'json_contains', 'json_exists', 'numeric_tolerance',
    'tool_called', 'event_present', 'event_sequence', 'token_budget',
}
PATHLESS_CHECK_KINDS = {'forbidden_tool', 'tool_called', 'event_present', 'event_sequence', 'token_budget'}
IDEM_TTL_SECONDS = 24 * 60 * 60


class ArtifactStore(Protocol):
    '''Load artifact bytes by id. Implemented by the B04 artifact service.'''

    async def get_bytes(self, artifact_id: uuid.UUID) -> bytes:  # pragma: no cover
        raise NotImplementedError


def canonical_json(value: Any) -> bytes:
    '''baseline-json/1: UTF-8 JSON, sorted keys, compact separators, no NaN.'''
    import json

    return json.dumps(
        value, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
        allow_nan=False,
    ).encode('utf-8')


def sha256_hex(value: Any) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


def deterministic_capture_policy_id(project_id: str) -> str:
    '''UUIDv5(namespace=project, name="metadata_only:v1") -- fixed profile ID.'''
    return str(uuid.uuid5(uuid.UUID(str(project_id)), CAPTURE_POLICY))


def normalize_event_envelope(event: dict) -> dict:
    '''Redact event payload metadata to allowlisted scalar fields.

    Credentials, nested structures and free-text reason are stripped: this is
    the metadata-only capture policy enforced before persistence.
    '''
    payload = event.get('payload') or {}
    if not isinstance(payload, dict):
        raise ValueError('payload must be an object')
    return {
        'schema_version': event.get('schema_version'),
        'event_id': event.get('event_id'),
        'run_id': event.get('run_id'),
        'producer_id': event.get('producer_id'),
        'producer_seq': event.get('producer_seq'),
        'event_type': event.get('event_type'),
        'observed_at': event.get('observed_at'),
        'capture_policy_id': event.get('capture_policy_id'),
        'parent_event_id': event.get('parent_event_id'),
        'payload': redact_metadata(payload),
    }


def _parse_event_uuid(value: Any, field: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError(f'{field} must be a valid UUID') from exc


def _parse_observed_at(value: Any) -> datetime:
    if isinstance(value, datetime):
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
    return parsed.astimezone(timezone.utc)


def _validate_payload_metadata(payload: dict) -> dict:
    redacted = redact_metadata(payload)
    for key in ('operation_id', 'content_artifact_id'):
        if key in redacted:
            redacted[key] = str(_parse_event_uuid(redacted[key], f'payload.{key}'))
    if 'name' in redacted:
        if not isinstance(redacted['name'], str) or len(redacted['name']) > 120:
            raise ValueError('payload.name must be a string of at most 120 characters')
    if 'outcome' in redacted:
        if redacted['outcome'] not in {'success', 'failure', 'unknown'}:
            raise ValueError('payload.outcome must be success, failure or unknown')
    for key in (
        'input_tokens', 'output_tokens',
        'missing_sequence_start', 'missing_sequence_end',
    ):
        if key in redacted:
            value = redacted[key]
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f'payload.{key} must be a non-negative integer')
    if 'redacted' in redacted and not isinstance(redacted['redacted'], bool):
        raise ValueError('payload.redacted must be a boolean')
    return redacted


def _prepare_event(event: dict, project_id: str) -> dict:
    if not isinstance(event, dict):
        raise ValueError('event must be an object')
    if event.get('schema_version') != 'afr-event/1':
        raise ValueError('schema_version must be afr-event/1')
    eid = _parse_event_uuid(event.get('event_id'), 'event_id')
    run_id = _parse_event_uuid(event.get('run_id'), 'run_id')
    producer_id = event.get('producer_id')
    if not isinstance(producer_id, str) or not 1 <= len(producer_id) <= 100:
        raise ValueError('producer_id must be a string of 1-100 characters')
    producer_seq = event.get('producer_seq')
    if isinstance(producer_seq, bool) or not isinstance(producer_seq, int) or producer_seq < 0:
        raise ValueError('producer_seq must be a non-negative integer')
    event_type = event.get('event_type')
    if event_type not in ALLOWED_EVENT_TYPES:
        raise ValueError(f'unsupported event_type {event_type}')
    observed_at = _parse_observed_at(event.get('observed_at'))
    capture_policy_id = _parse_event_uuid(event.get('capture_policy_id'), 'capture_policy_id')
    if str(capture_policy_id) != deterministic_capture_policy_id(project_id):
        raise ValueError('capture_policy_id does not match the project capture policy')
    parent_raw = event.get('parent_event_id')
    parent_event_id = (
        str(_parse_event_uuid(parent_raw, 'parent_event_id'))
        if parent_raw is not None else None
    )
    payload = event.get('payload')
    if not isinstance(payload, dict):
        raise ValueError('payload must be an object')
    redacted_payload = _validate_payload_metadata(payload)
    observed_text = observed_at.isoformat().replace('+00:00', 'Z')
    envelope = {
        'schema_version': 'afr-event/1',
        'event_id': str(eid),
        'run_id': str(run_id),
        'producer_id': producer_id,
        'producer_seq': producer_seq,
        'event_type': event_type,
        'observed_at': observed_text,
        'capture_policy_id': str(capture_policy_id),
        'parent_event_id': parent_event_id,
        'payload': redacted_payload,
    }
    return {
        'event_id': str(eid),
        'run_id': str(run_id),
        'producer_id': producer_id,
        'producer_seq': producer_seq,
        'event_type': event_type,
        'observed_at': observed_at,
        'payload_sha256': digest_of(envelope),
        'content_sha256': sha256_hex(envelope),
        'envelope': envelope,
    }


def _same_stored_event(existing: Event, prepared: dict) -> bool:
    envelope = existing.envelope or {}
    return (
        existing.payload_sha256 == prepared['payload_sha256']
        and str(existing.run_id) == prepared['run_id']
        and existing.producer_id == prepared['producer_id']
        and int(existing.producer_seq) == prepared['producer_seq']
        and existing.event_type == prepared['event_type']
        and existing.observed_at == prepared['observed_at']
        and envelope.get('parent_event_id') == prepared['envelope'].get('parent_event_id')
        and envelope.get('payload') == prepared['envelope'].get('payload')
    )


class FlightRecorderService:
    '''Core AFR business logic over asyncpg-backed SQLAlchemy sessions.'''

    def __init__(self, db: AsyncSession, artifact_store: ArtifactStore | None = None):
        self.db = db
        self.artifact_store = artifact_store

    # ---------------------------------------------------------------- project

    async def create_project(
        self, organization_id: str, actor_id: str, idempotency_key: str,
        name: str, content_capture: str = 'metadata_only',
        external_transfer: bool = False,
    ) -> dict:
        '''Atomically create a project under organization-scoped idempotency.

        Project creation is an organization-level operation: no project exists
        yet, so the idempotency lock lives in
        core.project_creation_idempotency keyed by (organization_id, actor_id,
        route, key). Project row, idempotency record and audit record commit in
        one transaction: concurrent identical requests create exactly one
        project; rollback strands nothing.
        '''
        oid = uuid.UUID(organization_id)
        aid = uuid.UUID(actor_id)
        key = uuid.UUID(idempotency_key)
        route = 'foundation_create_project'
        request_sha = sha256_hex({
            'route': route, 'organization_id': str(oid), 'actor_id': str(aid),
            'name': name, 'content_capture': content_capture,
            'external_transfer': bool(external_transfer),
        })

        existing = await self._fetch_idempotency(route, oid, aid, key, project_scoped=False)
        if existing is not None:
            if existing.request_sha256 != request_sha:
                raise HTTPException(
                    status_code=409,
                    detail={'code': 'conflict', 'message': 'idempotency key reused with a different project request'},
                )
            return self._project_from_body(existing.response_body)

        project_id = uuid.uuid4()
        try:
            self.db.add(Project(
                id=project_id, organization_id=oid, name=name,
                content_capture=content_capture,
                external_transfer=bool(external_transfer),
            ))
            self.db.add(ProjectCreationIdempotency(
                organization_id=oid, actor_id=aid, route=route, key=key,
                request_sha256=request_sha,
                response_status=201,
                response_body={
                    'project_id': str(project_id), 'name': name,
                    'content_capture': content_capture,
                    'external_transfer': bool(external_transfer),
                },
                expires_at=datetime.now(timezone.utc) + timedelta(seconds=IDEM_TTL_SECONDS),
            ))
            await self.db.flush()
        except IntegrityError:
            await self.db.rollback()
            await self._reset_org_context(oid)
            existing = await self._fetch_idempotency(route, oid, aid, key, project_scoped=False)
            if existing is None:
                raise
            if existing.request_sha256 != request_sha:
                raise HTTPException(
                    status_code=409,
                    detail={'code': 'conflict', 'message': 'idempotency key reused with a different project request'},
                )
            return self._project_from_body(existing.response_body)
        await self.db.commit()
        return self._project_from_body({
            'project_id': str(project_id), 'name': name,
            'content_capture': content_capture,
            'external_transfer': bool(external_transfer),
        })

    @staticmethod
    def _project_from_body(body: dict) -> dict:
        return {
            'id': body['project_id'], 'name': body['name'],
            'content_capture': body['content_capture'],
            'external_transfer': body['external_transfer'],
            'revision': 1,
            'created_at': datetime.now(timezone.utc).isoformat(),
        }

    async def _reset_project_context(self, project_id: uuid.UUID) -> None:
        await self.db.execute(
            text("SELECT set_config('baseline.project_id', :pid, true)"),
            {'pid': str(project_id)},
        )

    async def _reset_org_context(self, organization_id: uuid.UUID) -> None:
        await self.db.execute(
            text("SELECT set_config('baseline.organization_id', :oid, true)"),
            {'oid': str(organization_id)},
        )

    async def _fetch_idempotency(
        self, route, scope_id: uuid.UUID, actor_id: uuid.UUID, key: uuid.UUID,
        project_scoped: bool = True,
    ):
        if project_scoped:
            from src.models.foundation import Idempotency as IdempotencyRow
            row = await self.db.scalar(select(IdempotencyRow).where(
                IdempotencyRow.project_id == scope_id, IdempotencyRow.actor_id == actor_id,
                IdempotencyRow.route == route, IdempotencyRow.key == key,
            ))
        else:
            from src.models.foundation import ProjectCreationIdempotency as PCI
            row = await self.db.scalar(select(PCI).where(
                PCI.organization_id == scope_id, PCI.actor_id == actor_id,
                PCI.route == route, PCI.key == key,
            ))
        if row is not None and idempotency_expired(row.expires_at):
            await self.db.delete(row)
            await self.db.flush()
            return None
        return row

    # ---------------------------------------------------------------- ingest

    async def ingest_batch(
        self, project_id: str, actor_id: str, idempotency_key: str,
        body: dict,
    ) -> dict:
        '''Atomically ingest an event batch.

        All-or-nothing: a schema/semantic error rejects the whole batch with no
        writes; a contradictory duplicate (same id with different content, or
        occupied producer_seq with a different id) rejects the batch with 409
        and no writes; identical duplicates are acknowledged as duplicates;
        valid new events are inserted with the run shell and a receipt
        returned.
        '''
        pid = uuid.UUID(project_id)
        aid = uuid.UUID(actor_id)
        key = uuid.UUID(idempotency_key)
        route = 'afr_ingest_events'

        events_in = body.get('events') or []
        if not 1 <= len(events_in) <= 500:
            raise HTTPException(
                status_code=422,
                detail={'code': 'invalid', 'message': 'batch must contain 1-500 events'},
            )

        prepared = []
        for event in events_in:
            try:
                prepared.append(_prepare_event(event, project_id))
            except ValueError as exc:
                raise HTTPException(
                    status_code=422,
                    detail={'code': 'invalid', 'message': f'invalid event: {exc}'},
                )

        request_sha = sha256_hex({
            'route': route, 'project_id': project_id, 'actor_id': actor_id,
            'events': [item['envelope'] for item in prepared],
        })

        existing = await self._fetch_idempotency(route, pid, aid, key)
        if existing is not None:
            if existing.request_sha256 != request_sha:
                raise HTTPException(
                    status_code=409,
                    detail={'code': 'conflict', 'message': 'idempotency key reused with a different batch'},
                )
            body_resp = existing.response_body or {}
            return {
                'accepted': list(body_resp.get('accepted', [])),
                'duplicates': list(body_resp.get('duplicates', [])),
                'request_id': str(body_resp.get('request_id', key)),
            }

        seen_ids: dict[str, str] = {}
        seen_seqs: dict[tuple, str] = {}
        accepted: list[str] = []
        duplicates: list[str] = []
        accepted_set: set[str] = set()
        run_ids: list[str] = []

        for item in prepared:
            eid = item['event_id']
            digest = item['content_sha256']
            if eid in seen_ids:
                if seen_ids[eid] != digest:
                    raise HTTPException(
                        status_code=409,
                        detail={'code': 'conflict', 'message': f'event {eid} repeated with different content'},
                    )
                duplicates.append(eid)
                continue
            seq_key = (item['run_id'], item['producer_id'], item['producer_seq'])
            if seq_key in seen_seqs:
                raise HTTPException(
                    status_code=409,
                    detail={
                        'code': 'conflict',
                        'message': f'producer sequence {seq_key} occupied by {seen_seqs[seq_key]}',
                    },
                )
            existing_event = await self.db.scalar(select(Event).where(
                Event.project_id == pid, Event.id == uuid.UUID(eid),
            ))
            if existing_event is not None:
                if not _same_stored_event(existing_event, item):
                    raise HTTPException(
                        status_code=409,
                        detail={'code': 'conflict', 'message': f'event {eid} exists with different content'},
                    )
                duplicates.append(eid)
                seen_ids[eid] = digest
                continue
            existing_seq = await self.db.scalar(select(Event.id).where(
                Event.project_id == pid, Event.run_id == uuid.UUID(item['run_id']),
                Event.producer_id == item['producer_id'],
                Event.producer_seq == item['producer_seq'],
            ))
            if existing_seq is not None:
                raise HTTPException(
                    status_code=409,
                    detail={'code': 'conflict', 'message': f'producer sequence {seq_key} occupied'},
                )
            seen_ids[eid] = digest
            seen_seqs[seq_key] = eid
            accepted.append(eid)
            accepted_set.add(eid)
            run_ids.append(item['run_id'])

        if accepted:
            cutoff = datetime.now(timezone.utc) - timedelta(days=1)
            recent = await self.db.scalar(select(func.count()).select_from(Event).where(
                Event.project_id == pid, Event.received_at >= cutoff,
            ))
            if int(recent or 0) + len(accepted) > settings.EVENT_DAILY_QUOTA:
                raise HTTPException(
                    status_code=429,
                    detail={'code': 'quota', 'message': 'project daily event quota exceeded'},
                )

        receipt_request_id = uuid.uuid4()
        try:
            run_rows: dict[str, Run] = {}
            for run_id in dict.fromkeys(run_ids):
                existing_run = await self.db.scalar(select(Run).where(
                    Run.project_id == pid, Run.id == uuid.UUID(run_id),
                ))
                if existing_run is None:
                    run_row = Run(
                        id=uuid.UUID(run_id), project_id=pid, state='recording',
                        revision=1, event_count=0, completeness=[],
                        verified_outcome='unscored',
                    )
                    self.db.add(run_row)
                    run_rows[run_id] = run_row
                else:
                    existing_run.revision = (existing_run.revision or 1) + 1
                    run_rows[run_id] = existing_run
            # Runs must exist before events reference their composite foreign key.
            if run_rows:
                await self.db.flush()

            for item in prepared:
                eid = item['event_id']
                if eid not in accepted_set:
                    continue  # duplicate: acknowledged, not stored again
                self.db.add(Event(
                    id=uuid.UUID(eid), project_id=pid,
                    run_id=uuid.UUID(item['run_id']),
                    producer_id=item['producer_id'],
                    producer_seq=item['producer_seq'],
                    event_type=item['event_type'],
                    observed_at=item['observed_at'],
                    payload_sha256=item['payload_sha256'],
                    envelope=item['envelope'],
                ))
            # Flush events so the run materialization below counts this batch.
            await self.db.flush()

            for run_id, run in run_rows.items():
                rows = (await self.db.scalars(select(Event).where(
                    Event.project_id == pid, Event.run_id == uuid.UUID(run_id),
                ))).all()
                run.event_count = len(rows)
                event_types = {row.event_type for row in rows}
                flags: set[str] = set()
                if 'run.finished' in event_types:
                    run.state = 'completed'
                else:
                    flags.add('missing_terminal')
                by_producer: dict[str, list[int]] = {}
                for row in rows:
                    by_producer.setdefault(row.producer_id, []).append(int(row.producer_seq))
                    if row.event_type == 'capture.dropped':
                        payload = (row.envelope or {}).get('payload') or {}
                        if (
                            payload.get('missing_sequence_start') is not None
                            or payload.get('missing_sequence_end') is not None
                        ):
                            flags.add('sequence_gap')
                for sequences in by_producer.values():
                    ordered = sorted(set(sequences))
                    if ordered and (
                        ordered[0] > 0
                        or any(b - a > 1 for a, b in zip(ordered, ordered[1:]))
                    ):
                        flags.add('sequence_gap')
                run.completeness = sorted(flags)

            self.db.add(Idempotency(
                project_id=pid, actor_id=aid, route=route, key=key,
                request_sha256=request_sha,
                response_status=202,
                response_body={
                    'accepted': accepted, 'duplicates': duplicates,
                    'request_id': str(receipt_request_id),
                },
                expires_at=datetime.now(timezone.utc) + timedelta(seconds=IDEM_TTL_SECONDS),
            ))
            self.db.add(Outbox(
                project_id=pid, kind='afr.events.ingested',
                body={
                    'request_id': str(receipt_request_id), 'project_id': project_id,
                    'accepted': accepted, 'duplicates': duplicates,
                },
            ))
            await self.db.flush()
        except IntegrityError:
            await self.db.rollback()
            raise HTTPException(
                status_code=409,
                detail={'code': 'conflict', 'message': 'batch conflicts with stored events'},
            )
        await self.db.commit()
        return {
            'accepted': accepted, 'duplicates': duplicates,
            'request_id': str(receipt_request_id),
        }

    # ---------------------------------------------------------------- runs

    async def list_runs(self, project_id: str, limit: int = 50, cursor: str | None = None) -> dict:
        pid = uuid.UUID(project_id)
        page_limit = min(max(int(limit), 1), 100)
        filters: dict[str, Any] = {}
        q = select(Run).where(Run.project_id == pid)
        if cursor:
            sort_values = decode_cursor(
                cursor, 'afr.runs', str(pid), filters, sort_length=2,
            )
            created_at = parse_cursor_datetime(sort_values[0])
            last_id = parse_cursor_uuid(sort_values[1])
            q = q.where(or_(
                Run.created_at < created_at,
                and_(Run.created_at == created_at, Run.id < last_id),
            ))
        q = (q.order_by(Run.created_at.desc(), Run.id.desc())
             .limit(page_limit + 1))
        runs = list((await self.db.scalars(q)).all())
        page = runs[:page_limit]
        return {
            'items': [self._run_dict(r) for r in page],
            'next_cursor': build_next_cursor(
                runs, page_limit,
                resource='afr.runs', scope=str(pid), filters=filters,
                sort_values=lambda r: [r.created_at.isoformat(), str(r.id)],
            ),
        }

    @staticmethod
    def _run_dict(run: Run) -> dict:
        return {
            'id': str(run.id), 'project_id': str(run.project_id),
            'state': run.state, 'revision': run.revision,
            'event_count': run.event_count,
            'completeness': list(run.completeness or []),
            'verified_outcome': run.verified_outcome,
            'created_at': run.created_at.isoformat(),
        }

    async def get_run(self, run_id: str, project_id: str | None = None) -> dict:
        rid = uuid.UUID(run_id)
        q = select(Run).where(Run.id == rid)
        if project_id is not None:
            q = q.where(Run.project_id == uuid.UUID(project_id))
        run = await self.db.scalar(q)
        if run is None:
            raise HTTPException(status_code=404, detail={'code': 'not_found', 'message': 'run not found'})
        return self._run_dict(run)

    async def list_events(
        self, run_id: str, project_id: str, limit: int = 50, cursor: str | None = None,
    ) -> dict:
        pid = uuid.UUID(project_id)
        rid = uuid.UUID(run_id)
        run = await self.db.scalar(select(Run).where(Run.id == rid, Run.project_id == pid))
        if run is None:
            raise HTTPException(status_code=404, detail={'code': 'not_found', 'message': 'run not found'})
        page_limit = min(max(int(limit), 1), 100)
        filters: dict[str, Any] = {'run_id': str(rid)}
        q = select(Event).where(Event.project_id == pid, Event.run_id == rid)
        if cursor:
            sort_values = decode_cursor(
                cursor, 'afr.events', str(pid), filters, sort_length=4,
            )
            received_at = parse_cursor_datetime(sort_values[0])
            producer_id = sort_values[1]
            try:
                producer_seq = int(sort_values[2])
            except (TypeError, ValueError):
                raise invalid_cursor() from None
            if not producer_id or producer_seq < 0:
                raise invalid_cursor()
            last_id = parse_cursor_uuid(sort_values[3])
            q = q.where(or_(
                Event.received_at > received_at,
                and_(
                    Event.received_at == received_at,
                    Event.producer_id > producer_id,
                ),
                and_(
                    Event.received_at == received_at,
                    Event.producer_id == producer_id,
                    Event.producer_seq > producer_seq,
                ),
                and_(
                    Event.received_at == received_at,
                    Event.producer_id == producer_id,
                    Event.producer_seq == producer_seq,
                    Event.id > last_id,
                ),
            ))
        q = (q.order_by(
            Event.received_at.asc(), Event.producer_id.asc(),
            Event.producer_seq.asc(), Event.id.asc(),
        ).limit(page_limit + 1))
        events = list((await self.db.scalars(q)).all())
        page = events[:page_limit]
        return {
            'items': [self._event_dict(e) for e in page],
            'next_cursor': build_next_cursor(
                events, page_limit,
                resource='afr.events', scope=str(pid), filters=filters,
                sort_values=lambda e: [
                    e.received_at.isoformat(), e.producer_id,
                    str(e.producer_seq), str(e.id),
                ],
            ),
        }

    @staticmethod
    def _event_dict(event: Event) -> dict:
        envelope = event.envelope or {}
        payload = envelope.get('payload') or {}
        return {
            'schema_version': envelope.get('schema_version', 'afr-event/1'),
            'event_id': str(event.id), 'run_id': str(event.run_id),
            'producer_id': event.producer_id, 'producer_seq': event.producer_seq,
            'event_type': event.event_type,
            'observed_at': event.observed_at.isoformat(),
            'capture_policy_id': envelope.get('capture_policy_id'),
            'parent_event_id': envelope.get('parent_event_id'),
            'payload': payload,
        }

    # ---------------------------------------------------------------- cases

    async def create_case(
        self, project_id: str, actor_id: str, idempotency_key: str, body: dict,
    ) -> dict:
        pid = uuid.UUID(project_id)
        aid = uuid.UUID(actor_id)
        key = uuid.UUID(idempotency_key)
        route = 'afr_create_case'
        request_sha = sha256_hex({
            'route': route, 'project_id': project_id, 'actor_id': actor_id,
            'run_id': body.get('run_id'), 'run_revision': body.get('run_revision'),
            'name': body.get('name'), 'mode': body.get('mode'),
            'checks': body.get('checks'),
            'fixture_artifact_ids': body.get('fixture_artifact_ids', []),
        })

        existing = await self._fetch_idempotency(route, pid, aid, key)
        if existing is not None:
            if existing.request_sha256 != request_sha:
                raise HTTPException(status_code=409, detail={'code': 'conflict'})
            return await self.get_case(str(existing.response_body['case_id']), project_id)

        run, checks, fixture_ids = await self._validate_case_definition(pid, body)
        run_id = run.id
        case_id = uuid.uuid4()
        manifest_input = self._case_manifest_input(
            run, body, checks, fixture_ids, version=1,
            family_id=str(case_id), parent_case_id=None,
        )
        manifest_sha = sha256_hex(manifest_input)
        definition = {
            'run_id': str(run_id), 'run_revision': run.revision, 'name': body['name'],
            'mode': body['mode'], 'checks': checks,
            'fixture_artifact_ids': [str(f) for f in fixture_ids],
        }
        case_created_at = datetime.now(timezone.utc)
        case_row = Case(
            id=case_id, project_id=pid, run_id=run_id, version=1,
            run_revision=run.revision, manifest_sha256=manifest_sha,
            definition=definition, created_at=case_created_at,
            family_id=case_id, parent_case_id=None,
        )
        try:
            self.db.add(case_row)
            self.db.add(Idempotency(
                project_id=pid, actor_id=aid, route=route, key=key,
                request_sha256=request_sha, response_status=201,
                response_body={'case_id': str(case_id), 'manifest_sha256': manifest_sha},
                expires_at=datetime.now(timezone.utc) + timedelta(seconds=IDEM_TTL_SECONDS),
            ))
            await self.db.flush()
        except IntegrityError:
            await self.db.rollback()
            await self._reset_project_context(pid)
            existing = await self._fetch_idempotency(route, pid, aid, key)
            if existing is None:
                raise
            if existing.request_sha256 != request_sha:
                raise HTTPException(status_code=409, detail={'code': 'conflict'})
            return await self.get_case(str(existing.response_body['case_id']), project_id)
        await self.db.commit()
        return self._case_dict(case_row)

    async def _validate_case_definition(self, pid: uuid.UUID, body: dict):
        '''Validate run revision, checks and fixture artifacts for a case body.'''
        run_id = uuid.UUID(str(body['run_id']))
        run = await self.db.scalar(select(Run).where(Run.id == run_id, Run.project_id == pid))
        if run is None:
            raise HTTPException(status_code=404, detail={'code': 'not_found', 'message': 'run not found'})
        if run.revision != int(body['run_revision']):
            raise HTTPException(status_code=409, detail={
                'code': 'conflict', 'message': 'run revision changed since case snapshot',
            })

        checks = body.get('checks') or []
        if not 1 <= len(checks) <= 100:
            raise HTTPException(
                status_code=422, detail={'code': 'invalid', 'message': 'checks must contain 1-100 items'},
            )
        for index, check in enumerate(checks):
            try:
                _validate_check_spec(check, index)
            except ValueError as exc:
                raise HTTPException(
                    status_code=422, detail={'code': 'invalid', 'message': str(exc)},
                )

        fixture_ids = [uuid.UUID(str(f)) for f in (body.get('fixture_artifact_ids') or [])]
        if len(fixture_ids) > 100:
            raise HTTPException(status_code=422, detail={'code': 'invalid', 'message': 'too many fixture artifacts'})
        for fid in fixture_ids:
            artifact = await self.db.scalar(select(Artifact).where(
                Artifact.id == fid, Artifact.project_id == pid,
            ))
            if artifact is None:
                raise HTTPException(status_code=404, detail={
                    'code': 'not_found', 'message': f'artifact {fid} not found in this project',
                })
        return run, checks, fixture_ids

    @staticmethod
    def _case_manifest_input(
        run, body, checks, fixture_ids, *, version, family_id, parent_case_id,
    ) -> dict:
        return {
            'run_id': str(run.id), 'run_revision': run.revision, 'name': body['name'],
            'mode': body['mode'], 'checks': checks,
            'fixture_artifact_ids': [str(f) for f in fixture_ids],
            'event_count': run.event_count,
            'version': version, 'family_id': family_id,
            'parent_case_id': parent_case_id,
        }

    async def revise_case(
        self, project_id: str, case_id: str, actor_id: str,
        idempotency_key: str, body: dict,
    ) -> dict:
        '''Create the next immutable version of a case in the same family.'''
        pid = uuid.UUID(project_id)
        aid = uuid.UUID(actor_id)
        key = uuid.UUID(idempotency_key)
        cid = uuid.UUID(case_id)
        route = 'afr_revise_case'
        request_sha = sha256_hex({
            'route': route, 'project_id': project_id, 'actor_id': actor_id,
            'case_id': case_id, 'run_id': body.get('run_id'),
            'run_revision': body.get('run_revision'), 'name': body.get('name'),
            'mode': body.get('mode'), 'checks': body.get('checks'),
            'fixture_artifact_ids': body.get('fixture_artifact_ids', []),
        })

        existing_idem = await self._fetch_idempotency(route, pid, aid, key)
        if existing_idem is not None:
            if existing_idem.request_sha256 != request_sha:
                raise HTTPException(status_code=409, detail={'code': 'conflict'})
            return await self.get_case(str(existing_idem.response_body['case_id']), project_id)

        previous = await self.db.scalar(select(Case).where(Case.id == cid, Case.project_id == pid))
        if previous is None:
            raise HTTPException(status_code=404, detail={'code': 'not_found', 'message': 'case not found'})
        latest_version = await self.db.scalar(select(func.max(Case.version)).where(
            Case.project_id == pid, Case.family_id == previous.family_id,
        ))
        if int(latest_version) != int(previous.version):
            raise HTTPException(status_code=409, detail={
                'code': 'conflict', 'message': 'case is not the latest version in its family',
            })

        run, checks, fixture_ids = await self._validate_case_definition(pid, body)
        new_case_id = uuid.uuid4()
        new_version = int(previous.version) + 1
        family_id = previous.family_id
        manifest_input = self._case_manifest_input(
            run, body, checks, fixture_ids, version=new_version,
            family_id=str(family_id), parent_case_id=str(previous.id),
        )
        manifest_sha = sha256_hex(manifest_input)
        definition = {
            'run_id': str(run.id), 'run_revision': run.revision, 'name': body['name'],
            'mode': body['mode'], 'checks': checks,
            'fixture_artifact_ids': [str(f) for f in fixture_ids],
        }
        case_created_at = datetime.now(timezone.utc)
        case_row = Case(
            id=new_case_id, project_id=pid, run_id=run.id, version=new_version,
            run_revision=run.revision, manifest_sha256=manifest_sha,
            definition=definition, created_at=case_created_at,
            family_id=family_id, parent_case_id=previous.id,
        )
        try:
            self.db.add(case_row)
            self.db.add(Idempotency(
                project_id=pid, actor_id=aid, route=route, key=key,
                request_sha256=request_sha, response_status=201,
                response_body={'case_id': str(new_case_id), 'manifest_sha256': manifest_sha},
                expires_at=datetime.now(timezone.utc) + timedelta(seconds=IDEM_TTL_SECONDS),
            ))
            await self.db.flush()
        except IntegrityError:
            await self.db.rollback()
            await self._reset_project_context(pid)
            existing_idem = await self._fetch_idempotency(route, pid, aid, key)
            if existing_idem is None:
                raise
            if existing_idem.request_sha256 != request_sha:
                raise HTTPException(status_code=409, detail={'code': 'conflict'})
            return await self.get_case(str(existing_idem.response_body['case_id']), project_id)
        await self.db.commit()
        return self._case_dict(case_row)

    @staticmethod
    def _case_dict(case: Case) -> dict:
        return {
            'id': str(case.id), 'project_id': str(case.project_id),
            'schema_version': 'afr-case/1', 'version': case.version,
            'manifest_sha256': case.manifest_sha256, 'definition': case.definition,
            'created_at': case.created_at.isoformat(),
            'family_id': str(getattr(case, 'family_id', None) or case.id),
            'parent_case_id': (
                str(case.parent_case_id) if getattr(case, 'parent_case_id', None) else None
            ),
        }

    async def get_case(self, case_id: str, project_id: str | None = None) -> dict:
        cid = uuid.UUID(case_id)
        q = select(Case).where(Case.id == cid)
        if project_id is not None:
            q = q.where(Case.project_id == uuid.UUID(project_id))
        case = await self.db.scalar(q)
        if case is None:
            raise HTTPException(status_code=404, detail={'code': 'not_found', 'message': 'case not found'})
        return self._case_dict(case)

    async def export_case_bundle(self, case_id: str, project_id: str) -> dict:
        '''Build a self-contained portable bundle for a frozen case.'''
        cid = uuid.UUID(case_id)
        pid = uuid.UUID(project_id)
        case = await self.db.scalar(select(Case).where(Case.id == cid, Case.project_id == pid))
        if case is None:
            raise HTTPException(status_code=404, detail={'code': 'not_found', 'message': 'case not found'})
        definition = case.definition or {}
        mode = str(definition.get('mode', 'recorded'))
        recording = None
        if mode == 'recorded':
            fixture_ids = definition.get('fixture_artifact_ids') or []
            recordings = [
                fid for fid in fixture_ids
                if await self.db.scalar(select(Artifact.id).where(
                    Artifact.id == uuid.UUID(str(fid)),
                    Artifact.project_id == pid, Artifact.state == 'ready',
                ))
            ]
            if len(recordings) != 1:
                raise HTTPException(status_code=409, detail={
                    'code': 'conflict',
                    'message': 'case recording artifact is unavailable for export',
                })
            try:
                raw = await self._load_recording(uuid.UUID(str(recordings[0])))
                recording = _parse_recording(raw)
            except (ValueError, HTTPException, OSError):
                raise HTTPException(status_code=409, detail={
                    'code': 'conflict',
                    'message': 'case recording artifact is unavailable for export',
                })
        event_rows = list((await self.db.scalars(select(Event).where(
            Event.project_id == pid, Event.run_id == case.run_id,
        ).order_by(
            Event.received_at.asc(), Event.producer_id.asc(),
            Event.producer_seq.asc(), Event.id.asc(),
        ))).all())
        return {
            'schema_version': 'afr-case-bundle/1',
            'exported_at': datetime.now(timezone.utc).isoformat(),
            'manifest_sha256': case.manifest_sha256,
            'case': self._case_dict(case),
            'recording': recording,
            'events': [self._event_dict(row) for row in event_rows],
        }

    async def list_cases(self, project_id: str, limit: int = 50, cursor: str | None = None) -> dict:
        pid = uuid.UUID(project_id)
        page_limit = min(max(int(limit), 1), 100)
        filters: dict[str, Any] = {}
        q = select(Case).where(Case.project_id == pid)
        if cursor:
            sort_values = decode_cursor(
                cursor, 'afr.cases', str(pid), filters, sort_length=2,
            )
            created_at = parse_cursor_datetime(sort_values[0])
            last_id = parse_cursor_uuid(sort_values[1])
            q = q.where(or_(
                Case.created_at < created_at,
                and_(Case.created_at == created_at, Case.id < last_id),
            ))
        q = (q.order_by(Case.created_at.desc(), Case.id.desc())
             .limit(page_limit + 1))
        cases = list((await self.db.scalars(q)).all())
        page = cases[:page_limit]
        return {
            'items': [self._case_dict(c) for c in page],
            'next_cursor': build_next_cursor(
                cases, page_limit,
                resource='afr.cases', scope=str(pid), filters=filters,
                sort_values=lambda c: [c.created_at.isoformat(), str(c.id)],
            ),
        }

    # ---------------------------------------------------------------- replays

    async def create_replay(
        self, project_id: str, actor_id: str, idempotency_key: str, body: dict,
    ) -> dict:
        pid = uuid.UUID(project_id)
        aid = uuid.UUID(actor_id)
        key = uuid.UUID(idempotency_key)
        route = 'afr_create_replay'
        request_sha = sha256_hex({
            'route': route, 'project_id': project_id, 'actor_id': actor_id,
            'case_id': body.get('case_id'), 'case_version': body.get('case_version'),
            'mode': body.get('mode'), 'maximum_seconds': body.get('maximum_seconds'),
        })

        existing = await self._fetch_idempotency(route, pid, aid, key)
        if existing is not None:
            if existing.request_sha256 != request_sha:
                raise HTTPException(status_code=409, detail={'code': 'conflict'})
            return await self._load_job_dict(str(existing.response_body['job_id']), pid)

        case_id = uuid.UUID(str(body['case_id']))
        case = await self.db.scalar(select(Case).where(Case.id == case_id, Case.project_id == pid))
        if case is None:
            raise HTTPException(status_code=404, detail={'code': 'not_found', 'message': 'case not found'})
        if case.version != int(body['case_version']):
            raise HTTPException(status_code=409, detail={
                'code': 'conflict', 'message': 'case version mismatch',
            })
        mode = str(body.get('mode', 'recorded'))
        if mode not in {'visual', 'recorded'}:
            raise HTTPException(status_code=422, detail={
                'code': 'invalid', 'message': 'mode must be visual or recorded',
            })
        case_mode = str((case.definition or {}).get('mode', 'recorded'))
        if mode != case_mode:
            raise HTTPException(status_code=409, detail={
                'code': 'conflict', 'message': 'replay mode must match case mode',
            })

        await self._check_replay_quota(pid, 1)
        job_id = uuid.uuid4()
        replay_id = uuid.uuid4()
        job_created_at = datetime.now(timezone.utc)
        try:
            self.db.add(Job(
                id=job_id, project_id=pid, kind='afr.replay', state='queued',
                payload={
                    'case_id': str(case_id), 'case_version': case.version,
                    'mode': mode,
                    'maximum_seconds': int(body.get('maximum_seconds', 30)),
                    'replay_id': str(replay_id),
                },
                attempt=0, revision=1, created_at=job_created_at,
            ))
            # Job rows must exist before replay rows reference them.
            await self.db.flush()
            self.db.add(Replay(
                id=replay_id, project_id=pid, case_id=case_id, job_id=job_id,
                mode=mode, result=None,
            ))
            self.db.add(Idempotency(
                project_id=pid, actor_id=aid, route=route, key=key,
                request_sha256=request_sha, response_status=202,
                response_body={'job_id': str(job_id), 'replay_id': str(replay_id)},
                expires_at=datetime.now(timezone.utc) + timedelta(seconds=IDEM_TTL_SECONDS),
            ))
            self.db.add(Outbox(
                project_id=pid, kind='afr.replay.requested',
                body={
                    'job_id': str(job_id), 'replay_id': str(replay_id),
                    'case_id': str(case_id), 'mode': mode,
                },
            ))
            await self.db.flush()
        except IntegrityError:
            await self.db.rollback()
            await self._reset_project_context(pid)
            existing = await self._fetch_idempotency(route, pid, aid, key)
            if existing is None:
                raise
            if existing.request_sha256 != request_sha:
                raise HTTPException(status_code=409, detail={'code': 'conflict'})
            return await self._load_job_dict(str(existing.response_body['job_id']), pid)
        await self.db.commit()
        return self._job_dict(str(job_id), project_id, job_created_at.isoformat())

    async def _check_replay_quota(self, pid: uuid.UUID, new_jobs: int) -> None:
        cutoff = datetime.now(timezone.utc) - timedelta(days=1)
        recent = await self.db.scalar(select(func.count()).select_from(Job).where(
            Job.project_id == pid, Job.kind == 'afr.replay',
            Job.created_at >= cutoff,
        ))
        if int(recent or 0) + int(new_jobs) > settings.REPLAY_DAILY_QUOTA:
            raise HTTPException(
                status_code=429,
                detail={'code': 'quota', 'message': 'project daily replay quota exceeded'},
            )

    async def create_replay_suite(
        self, project_id: str, actor_id: str, idempotency_key: str, body: dict,
    ) -> dict:
        '''Queue one recorded replay job for each latest case in the project.'''
        pid = uuid.UUID(project_id)
        aid = uuid.UUID(actor_id)
        key = uuid.UUID(idempotency_key)
        route = 'afr_create_replay_suite'
        raw_ids = [str(c) for c in (body.get('case_ids') or [])]
        maximum_seconds = max(1, min(int(body.get('maximum_seconds', 30)), 300))
        request_sha = sha256_hex({
            'route': route, 'project_id': project_id, 'actor_id': actor_id,
            'case_ids': raw_ids, 'maximum_seconds': maximum_seconds,
        })

        existing = await self._fetch_idempotency(route, pid, aid, key)
        if existing is not None:
            if existing.request_sha256 != request_sha:
                raise HTTPException(status_code=409, detail={'code': 'conflict'})
            return existing.response_body

        if raw_ids:
            wanted = [uuid.UUID(x) for x in raw_ids]
            selected = list((await self.db.scalars(select(Case).where(
                Case.project_id == pid, Case.id.in_(wanted),
            ))).all())
            found = {c.id for c in selected}
            missing = [str(w) for w in wanted if w not in found]
            if missing:
                raise HTTPException(status_code=404, detail={
                    'code': 'not_found', 'message': f'case {missing[0]} not found in this project',
                })
            family_ids = {c.family_id or c.id for c in selected}
            rows = list((await self.db.scalars(select(Case).where(
                Case.project_id == pid, Case.family_id.in_(family_ids),
            ))).all())
        else:
            rows = list((await self.db.scalars(select(Case).where(
                Case.project_id == pid,
            ))).all())

        latest_by_family: dict[uuid.UUID, Case] = {}
        for case in rows:
            family = case.family_id or case.id
            current = latest_by_family.get(family)
            if current is None or int(case.version) > int(current.version):
                latest_by_family[family] = case
        cases = sorted(
            latest_by_family.values(), key=lambda c: (c.created_at, str(c.id)),
        )
        if not cases:
            raise HTTPException(
                status_code=422,
                detail={'code': 'invalid', 'message': 'no cases available to replay'},
            )
        if len(cases) > 100:
            raise HTTPException(
                status_code=422,
                detail={'code': 'invalid', 'message': 'too many cases in suite (maximum 100)'},
            )
        await self._check_replay_quota(pid, len(cases))

        batch_id = uuid.uuid4()
        job_created_at = datetime.now(timezone.utc)
        job_rows: list[Job] = []
        replay_rows: list[Replay] = []
        outbox_rows: list[Outbox] = []
        job_dicts: list[dict] = []
        for case in cases:
            mode = str((case.definition or {}).get('mode', 'recorded'))
            if mode not in {'visual', 'recorded'}:
                mode = 'recorded'
            job_id = uuid.uuid4()
            replay_id = uuid.uuid4()
            job_rows.append(Job(
                id=job_id, project_id=pid, kind='afr.replay', state='queued',
                payload={
                    'case_id': str(case.id), 'case_version': case.version,
                    'mode': mode, 'maximum_seconds': maximum_seconds,
                    'replay_id': str(replay_id),
                },
                attempt=0, revision=1, created_at=job_created_at,
            ))
            replay_rows.append(Replay(
                id=replay_id, project_id=pid, case_id=case.id, job_id=job_id,
                mode=mode, result=None,
            ))
            outbox_rows.append(Outbox(
                project_id=pid, kind='afr.replay.requested',
                body={
                    'job_id': str(job_id), 'replay_id': str(replay_id),
                    'case_id': str(case.id), 'mode': mode,
                },
            ))
            job_dicts.append(self._job_dict(
                str(job_id), project_id, job_created_at.isoformat(),
            ))

        response_body = {
            'jobs': job_dicts, 'case_count': len(job_dicts),
            'request_id': str(batch_id),
        }
        try:
            self.db.add_all(job_rows)
            # Job rows must exist before replay rows reference them.
            await self.db.flush()
            self.db.add_all(replay_rows)
            self.db.add_all(outbox_rows)
            self.db.add(Idempotency(
                project_id=pid, actor_id=aid, route=route, key=key,
                request_sha256=request_sha, response_status=202,
                response_body=response_body,
                expires_at=datetime.now(timezone.utc) + timedelta(seconds=IDEM_TTL_SECONDS),
            ))
            await self.db.flush()
        except IntegrityError:
            await self.db.rollback()
            await self._reset_project_context(pid)
            existing = await self._fetch_idempotency(route, pid, aid, key)
            if existing is None:
                raise
            if existing.request_sha256 != request_sha:
                raise HTTPException(status_code=409, detail={'code': 'conflict'})
            return existing.response_body
        await self.db.commit()
        return response_body

    async def get_replay(self, replay_id: str, project_id: str | None = None) -> dict:
        rid = uuid.UUID(replay_id)
        q = select(Replay).where(Replay.id == rid)
        if project_id is not None:
            q = q.where(Replay.project_id == uuid.UUID(project_id))
        replay = await self.db.scalar(q)
        if replay is None:
            raise HTTPException(status_code=404, detail={'code': 'not_found', 'message': 'replay not found'})
        if replay.result is None:
            raise HTTPException(
                status_code=409,
                detail={'code': 'conflict', 'message': 'replay is not complete'},
            )
        result = replay.result
        return {
            'id': str(replay.id), 'job_id': str(replay.job_id),
            'case_id': str(replay.case_id),
            'state': result.get('state', 'unscored'),
            'network_calls': int(result.get('network_calls', 0)),
            'checks': result.get('checks', []),
            'manifest_sha256': result.get('manifest_sha256', ''),
        }

    # ---------------------------------------------------------------- replay execution (worker entry)

    async def compute_replay_result(self, replay_id: uuid.UUID) -> dict:
        '''Compute a recorded replay result fail-closed: zero network calls, no live fallback.

        Pure read+compute: writes nothing. The worker finalizes with a fenced
        job transition. Missing recording fails closed as `error`.
        '''
        replay = await self.db.scalar(select(Replay).where(Replay.id == replay_id))
        if replay is None:
            raise ValueError('replay not found')
        case = await self.db.scalar(select(Case).where(Case.id == replay.case_id))
        if case is None:
            raise ValueError('case not found')

        definition = case.definition or {}
        mode = str(definition.get('mode', 'recorded'))
        checks = definition.get('checks') or []

        checks_out: list[dict] = []
        state = 'pass'

        if mode == 'recorded':
            fixture_ids = definition.get('fixture_artifact_ids') or []
            recordings = [
                fid for fid in fixture_ids
                if await self.db.scalar(select(Artifact.id).where(
                    Artifact.id == uuid.UUID(str(fid)),
                    Artifact.project_id == replay.project_id,
                    Artifact.state == 'ready',
                ))
            ]
            if len(recordings) != 1:
                state = 'error'
                checks_out = [
                    {'index': i, 'outcome': 'error',
                     'reason': f'expected exactly one ready recording artifact, found {len(recordings)}'}
                    for i in range(len(checks))
                ]
            else:
                try:
                    recording_bytes = await self._load_recording(uuid.UUID(str(recordings[0])))
                    recording = _parse_recording(recording_bytes)
                except ValueError as exc:
                    state = 'error'
                    checks_out = [
                        {'index': i, 'outcome': 'error',
                         'reason': f'invalid recording artifact: {exc}'[:500]}
                        for i in range(len(checks))
                    ]
                else:
                    final_output = recording.get('final_output') or {}
                    final_state = recording.get('final_state') or {}
                    tool_results = recording.get('tool_results') or []
                    event_rows = list((await self.db.scalars(select(Event).where(
                        Event.project_id == replay.project_id, Event.run_id == case.run_id,
                    ).order_by(
                        Event.received_at.asc(), Event.producer_id.asc(),
                        Event.producer_seq.asc(), Event.id.asc(),
                    ))).all())
                    events = [{
                        'event_type': row.event_type,
                        'payload': (row.envelope or {}).get('payload') or {},
                    } for row in event_rows]
                    for index, check in enumerate(checks):
                        outcome, reason = _evaluate_check(
                            check, final_output, final_state, tool_results, events,
                        )
                        checks_out.append({'index': index, 'outcome': outcome, 'reason': reason})
                        if outcome != 'pass':
                            state = 'fail'
        else:
            checks_out = [
                {'index': i, 'outcome': 'unscored',
                 'reason': 'visual playback presents captured data only; no executable checks'}
                for i in range(len(checks))
            ]
            state = 'unscored'

        return {
            'id': str(replay_id), 'job_id': str(replay.job_id),
            'case_id': str(replay.case_id), 'state': state,
            'network_calls': 0, 'checks': checks_out,
            'manifest_sha256': case.manifest_sha256,
        }

    async def finalize_replay(
        self, replay_id: uuid.UUID, result: dict, job_id: uuid.UUID, fence: int,
        *, commit: bool = True,
    ) -> bool:
        '''Atomically publish the replay result and terminal job state.

        Returns False if the fence no longer matches (stale attempt: caller
        must not treat this as success).
        '''
        terminal_state = {
            'pass': 'succeeded', 'fail': 'failed', 'error': 'failed',
            'unscored': 'succeeded',
        }.get(result['state'], 'failed')
        complete = (
            update(Job)
            .where(Job.id == job_id)
            .where(Job.fence == fence)
            .where(Job.state.in_({'leased', 'running'}))
            .where(Job.lease_until.is_not(None))
            .where(Job.lease_until > func.now())
            .values(
                state=terminal_state,
                revision=Job.revision + 1,
                result_id=replay_id,
                lease_until=None,
                updated_at=func.now(),
            )
        )
        result_proxy = await self.db.execute(complete)
        if result_proxy.rowcount == 0:
            await self.db.rollback()
            return False
        replay = await self.db.scalar(select(Replay).where(Replay.id == replay_id))
        if replay is None:
            await self.db.rollback()
            return False
        replay.result = result
        if commit:
            await self.db.commit()
        else:
            await self.db.flush()
        return True

    async def _load_recording(self, artifact_id: uuid.UUID) -> bytes:
        if self.artifact_store is None:
            raise ValueError('recording artifact store is not configured')
        return await self.artifact_store.get_bytes(artifact_id)

    async def _load_job_dict(self, job_id: str, project_id: uuid.UUID) -> dict:
        job = await self.db.scalar(select(Job).where(
            Job.id == uuid.UUID(job_id), Job.project_id == project_id,
        ))
        if job is None:
            raise HTTPException(
                status_code=404, detail={'code': 'not_found', 'message': 'job not found'},
            )
        return self._job_dict(
            str(job.id), str(job.project_id), job.created_at.isoformat(),
            job.state, job.attempt, job.revision,
            str(job.result_id) if job.result_id else None, job.error_code,
        )

    @staticmethod
    def _job_dict(
        job_id: str, project_id: str, created_at: str, state: str = 'queued',
        attempt: int = 0, revision: int = 1,
        result_id: str | None = None, error_code: str | None = None,
    ) -> dict:
        return {
            'id': job_id, 'project_id': project_id, 'kind': 'afr.replay',
            'state': state, 'attempt': attempt, 'revision': revision,
            'created_at': created_at, 'result_id': result_id,
            'error_code': error_code,
        }


def digest_of(event: dict) -> str:
    return sha256_hex(event.get('payload') or {})


def _validate_json_pointer(path: str) -> None:
    if path == '':
        return
    if not path.startswith('/'):
        raise ValueError('JSON pointer must start with "/"')
    for token in path[1:].split('/'):
        token.replace('~1', '/').replace('~0', '~')  # syntactic validation only


def _json_pointer_get(document: Any, path: str):
    '''Resolve RFC 6901 pointer. Raises KeyError/IndexError when missing.'''
    if path == '':
        return document
    if not path.startswith('/'):
        raise KeyError(path)
    cur = document
    for token in path[1:].split('/'):
        token = token.replace('~1', '/').replace('~0', '~')
        if isinstance(cur, list):
            if token == '-' or not token.isdigit() or int(token) >= len(cur):
                raise KeyError(token)
            cur = cur[int(token)]
        elif isinstance(cur, dict):
            if token not in cur:
                raise KeyError(token)
            cur = cur[token]
        else:
            raise KeyError(token)
    return cur


def _json_equal(a: Any, b: Any) -> bool:
    '''Type-aware deep equality (bool != int, int != float).'''
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        if set(a) != set(b):
            return False
        return all(_json_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        if len(a) != len(b):
            return False
        return all(_json_equal(x, y) for x, y in zip(a, b))
    return a == b


def _validate_check_spec(check: dict, index: int) -> None:
    '''Validate one check definition before it is frozen into a case.'''
    if not isinstance(check, dict):
        raise ValueError(f'check at index {index} must be an object')
    kind = check.get('kind')
    if kind not in ALLOWED_CHECK_KINDS:
        raise ValueError(f'unsupported check kind at index {index}')
    path = check.get('path', '')
    if not isinstance(path, str):
        raise ValueError(f'invalid JSON pointer path at index {index}')
    if kind in PATHLESS_CHECK_KINDS:
        if path != '':
            raise ValueError(f'check {kind} at index {index} requires an empty path')
    else:
        if not path.startswith('/'):
            raise ValueError(f'invalid JSON pointer path at index {index}')
        _validate_json_pointer(path)
    expected = check.get('expected')
    if kind in ('forbidden_tool', 'tool_called', 'event_present'):
        if not isinstance(expected, str) or not expected:
            raise ValueError(f'check {kind} at index {index} requires a non-empty string expected')
    elif kind == 'event_sequence':
        if (
            not isinstance(expected, list) or not expected
            or not all(isinstance(item, str) and item for item in expected)
        ):
            raise ValueError(
                f'event_sequence at index {index} requires a non-empty array of event types'
            )
    elif kind == 'token_budget':
        if isinstance(expected, bool) or not isinstance(expected, int) or expected < 0:
            raise ValueError(f'token_budget at index {index} requires a non-negative integer expected')
    elif kind == 'json_exists':
        if not isinstance(expected, bool):
            raise ValueError(f'json_exists at index {index} requires a boolean expected')
    elif kind == 'numeric_tolerance':
        if isinstance(expected, bool) or not isinstance(expected, (int, float)):
            raise ValueError(f'numeric_tolerance at index {index} requires a numeric expected')
        tolerance = check.get('tolerance', 0)
        if isinstance(tolerance, bool) or not isinstance(tolerance, (int, float)) or tolerance < 0:
            raise ValueError(f'numeric_tolerance at index {index} requires tolerance >= 0')
    elif 'expected' not in check:
        raise ValueError(f'check at index {index} requires expected')


def _json_contains(actual: Any, expected: Any) -> bool:
    '''Deep containment: dict keys subset, list items present, string substring.'''
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return False
        return all(k in actual and _json_contains(actual[k], v) for k, v in expected.items())
    if isinstance(expected, list):
        if not isinstance(actual, list):
            return False
        return all(
            any(_json_equal(item, act) or _json_contains(act, item) for act in actual)
            for item in expected
        )
    if isinstance(expected, str) and isinstance(actual, str):
        return expected in actual
    return _json_equal(actual, expected)


def _event_type(event: Any):
    if isinstance(event, dict):
        return event.get('event_type')
    return event


def _event_payload(event: Any) -> dict:
    if isinstance(event, dict):
        payload = event.get('payload')
        return payload if isinstance(payload, dict) else {}
    return {}


def _evaluate_check(
    check: dict, final_output: dict, final_state: dict,
    tool_results: list[dict], events: list | None = None,
) -> tuple[str, str]:
    kind = check.get('kind')
    path = check.get('path', '')
    expected = check.get('expected')
    events = events or []

    try:
        if kind == 'json_equals':
            actual = _json_pointer_get(final_output, path)
            ok = _json_equal(actual, expected)
        elif kind == 'mock_state_equals':
            actual = _json_pointer_get(final_state, path)
            ok = _json_equal(actual, expected)
        elif kind == 'json_contains':
            actual = _json_pointer_get(final_output, path)
            ok = _json_contains(actual, expected)
        elif kind == 'json_exists':
            if not isinstance(expected, bool):
                return 'error', 'json_exists expected must be boolean'
            try:
                _json_pointer_get(final_output, path)
                exists = True
            except KeyError:
                exists = False
            ok = exists == expected
        elif kind == 'numeric_tolerance':
            actual = _json_pointer_get(final_output, path)
            tolerance = check.get('tolerance', 0)
            if (
                isinstance(actual, bool) or isinstance(expected, bool)
                or not isinstance(actual, (int, float))
                or not isinstance(expected, (int, float))
                or isinstance(tolerance, bool)
                or not isinstance(tolerance, (int, float))
                or tolerance < 0
            ):
                return 'error', 'numeric_tolerance requires numeric values and tolerance >= 0'
            ok = abs(actual - expected) <= tolerance
        elif kind == 'forbidden_tool':
            if path != '':
                return 'error', 'forbidden_tool path must be empty'
            forbidden = str(expected)
            used = [r.get('tool') for r in tool_results if isinstance(r, dict)]
            ok = forbidden not in used
        elif kind == 'tool_called':
            if path != '':
                return 'error', 'tool_called path must be empty'
            used = [r.get('tool') for r in tool_results if isinstance(r, dict)]
            ok = expected in used
        elif kind == 'event_present':
            if path != '':
                return 'error', 'event_present path must be empty'
            ok = expected in [_event_type(event) for event in events]
        elif kind == 'event_sequence':
            if path != '':
                return 'error', 'event_sequence path must be empty'
            if not isinstance(expected, list) or not expected:
                return 'error', 'event_sequence requires a non-empty array'
            remaining = list(expected)
            for event in events:
                if remaining and _event_type(event) == remaining[0]:
                    remaining.pop(0)
            ok = not remaining
        elif kind == 'token_budget':
            if path != '':
                return 'error', 'token_budget path must be empty'
            if isinstance(expected, bool) or not isinstance(expected, int) or expected < 0:
                return 'error', 'token_budget requires a non-negative integer expected'
            total = 0
            for event in events:
                payload = _event_payload(event)
                for key in ('input_tokens', 'output_tokens'):
                    value = payload.get(key)
                    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                        total += value
            ok = total <= expected
        else:
            return 'error', f'unsupported check kind {kind}'
    except KeyError:
        return 'fail', 'pointer path not present in recording'
    except Exception as exc:  # pragma: no cover - defensive
        return 'error', f'check evaluation error: {exc}'

    return ('pass', 'check matched recording') if ok else ('fail', 'check did not match recording')


def _parse_recording(raw: bytes) -> dict:
    import json

    try:
        document = json.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f'recording artifact is not valid JSON: {exc}')
    if not isinstance(document, dict):
        raise ValueError('recording artifact must be a JSON object')
    if document.get('schema_version') != 'afr-recording/1':
        raise ValueError('unsupported recording schema_version')
    return document
