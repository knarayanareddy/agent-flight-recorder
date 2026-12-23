'''API routes for Agent Flight Recorder (AFR) -- real, database-backed.

All mutating routes require Idempotency-Key (UUIDv4). Object routes resolve the
object's actual project and return 404 when it does not match the authorized
project context (never a cross-project oracle).
'''

from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Path as PathParam, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.deps import (
    require_object_capability,
    require_project_capability,
    verify_idempotency_key,
)
from src.core.database import get_db_session, set_rls_context
from src.core.security import UserContext
from src.services.afr import FlightRecorderService
from src.services.artifact import FilesystemArtifactStore

router = APIRouter()

_artifact_store = FilesystemArtifactStore()


class Event(BaseModel):
    model_config = ConfigDict(extra='forbid')
    schema_version: str = 'afr-event/1'
    event_id: str
    run_id: str
    producer_id: str = Field(min_length=1, max_length=100)
    producer_seq: int = Field(ge=0)
    event_type: str
    observed_at: str
    capture_policy_id: str
    parent_event_id: str | None = None
    payload: dict[str, Any]


class EventBatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    events: list[Event] = Field(min_length=1, max_length=500)


class BatchReceipt(BaseModel):
    model_config = ConfigDict(extra='forbid')
    accepted: list[str]
    duplicates: list[str]
    request_id: str


class Run(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str
    project_id: str
    state: str
    revision: int = Field(ge=1)
    event_count: int = Field(ge=0)
    completeness: list[str] = []
    verified_outcome: str = 'unscored'
    created_at: str


class RunPage(BaseModel):
    model_config = ConfigDict(extra='forbid')
    items: list[Run]
    next_cursor: str | None


class EventPage(BaseModel):
    model_config = ConfigDict(extra='forbid')
    items: list[Event]
    next_cursor: str | None


class ReplayCreate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    case_id: str
    case_version: int = Field(ge=1)
    mode: str = 'recorded'
    maximum_seconds: int = Field(default=30, ge=1, le=300)


class CaseCreate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    run_id: str
    run_revision: int = Field(ge=1)
    name: str = Field(min_length=1, max_length=120)
    mode: str = 'recorded'
    checks: list[dict[str, Any]] = Field(min_length=1, max_length=100)
    fixture_artifact_ids: list[str] = []


class Case(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str
    project_id: str
    schema_version: str = 'afr-case/1'
    version: int
    manifest_sha256: str
    definition: dict[str, Any]
    created_at: str
    family_id: str | None = None
    parent_case_id: str | None = None


class ReplaySuiteCreate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    case_ids: list[str] = Field(default_factory=list, max_length=100)
    maximum_seconds: int = Field(default=30, ge=1, le=300)


class ReplayBatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    jobs: list['Job']
    case_count: int = Field(ge=0)
    request_id: str


class CaseBundle(BaseModel):
    model_config = ConfigDict(extra='forbid')
    schema_version: str
    exported_at: str
    manifest_sha256: str
    case: Case
    recording: dict[str, Any] | None = None
    events: list[Event] = Field(default_factory=list)


class CasePage(BaseModel):
    model_config = ConfigDict(extra='forbid')
    items: list[Case]
    next_cursor: str | None


class Job(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str
    project_id: str
    kind: str
    state: str
    attempt: int = Field(ge=0)
    revision: int = Field(ge=1)
    created_at: str
    result_id: str | None = None
    error_code: str | None = None


class ReplayCheck(BaseModel):
    model_config = ConfigDict(extra='forbid')
    index: int = Field(ge=0)
    outcome: str
    reason: str = Field(max_length=500)


class ReplayResult(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str
    job_id: str
    case_id: str
    state: str
    network_calls: int
    checks: list[ReplayCheck]
    manifest_sha256: str


ReplayBatch.model_rebuild()


def _service(db: AsyncSession = Depends(get_db_session)) -> FlightRecorderService:
    return FlightRecorderService(db, artifact_store=_artifact_store)


@router.post(
    '/projects/{project_id}/afr/events:batch',
    response_model=BatchReceipt,
    status_code=status.HTTP_202_ACCEPTED,
)
async def afr_ingest_events(
    project_id: str = PathParam(...),
    body: EventBatch = ...,
    user: UserContext = Depends(require_project_capability('operator')),
    idemp: str = Depends(verify_idempotency_key),
    svc: FlightRecorderService = Depends(_service),
    db: AsyncSession = Depends(get_db_session),
):
    await set_rls_context(db, user.organization_id, project_id)
    receipt = await svc.ingest_batch(project_id, user.user_id, idemp, body.model_dump())
    return BatchReceipt(
        accepted=receipt['accepted'], duplicates=receipt['duplicates'],
        request_id=receipt['request_id'],
    )


@router.get('/projects/{project_id}/afr/runs', response_model=RunPage)
async def afr_list_runs(
    project_id: str = PathParam(...),
    limit: int = Query(50, ge=1, le=100),
    cursor: str | None = Query(None, max_length=2048),
    user: UserContext = Depends(require_project_capability('viewer')),
    svc: FlightRecorderService = Depends(_service),
    db: AsyncSession = Depends(get_db_session),
):
    await set_rls_context(db, user.organization_id, project_id)
    return await svc.list_runs(project_id, limit=limit, cursor=cursor)


@router.get('/afr/runs/{run_id}', response_model=Run)
async def afr_get_run(
    run_id: str = PathParam(...),
    x_project_id: str | None = Header(None, alias='X-Project-Id'),
    user: UserContext = Depends(require_object_capability('viewer')),
    svc: FlightRecorderService = Depends(_service),
    db: AsyncSession = Depends(get_db_session),
):
    if not x_project_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={'code': 'forbidden', 'message': 'project context required'},
        )
    await set_rls_context(db, user.organization_id, x_project_id)
    return await svc.get_run(run_id, x_project_id)


@router.get('/afr/runs/{run_id}/events', response_model=EventPage)
async def afr_list_events(
    run_id: str = PathParam(...),
    x_project_id: str | None = Header(None, alias='X-Project-Id'),
    limit: int = Query(50, ge=1, le=100),
    cursor: str | None = Query(None, max_length=2048),
    user: UserContext = Depends(require_object_capability('analyst')),
    svc: FlightRecorderService = Depends(_service),
    db: AsyncSession = Depends(get_db_session),
):
    if not x_project_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={'code': 'forbidden', 'message': 'project context required'},
        )
    await set_rls_context(db, user.organization_id, x_project_id)
    return await svc.list_events(run_id, x_project_id, limit=limit, cursor=cursor)


@router.post(
    '/projects/{project_id}/afr/cases',
    response_model=Case,
    status_code=status.HTTP_201_CREATED,
)
async def afr_create_case(
    project_id: str = PathParam(...),
    body: CaseCreate = ...,
    user: UserContext = Depends(require_project_capability('analyst')),
    idemp: str = Depends(verify_idempotency_key),
    svc: FlightRecorderService = Depends(_service),
    db: AsyncSession = Depends(get_db_session),
):
    await set_rls_context(db, user.organization_id, project_id)
    return await svc.create_case(project_id, user.user_id, idemp, body.model_dump())


@router.get('/projects/{project_id}/afr/cases', response_model=CasePage)
async def afr_list_cases(
    project_id: str = PathParam(...),
    limit: int = Query(50, ge=1, le=100),
    cursor: str | None = Query(None, max_length=2048),
    user: UserContext = Depends(require_project_capability('analyst')),
    svc: FlightRecorderService = Depends(_service),
    db: AsyncSession = Depends(get_db_session),
):
    await set_rls_context(db, user.organization_id, project_id)
    return await svc.list_cases(project_id, limit=limit, cursor=cursor)


@router.post(
    '/projects/{project_id}/afr/cases/{case_id}/versions',
    response_model=Case,
    status_code=status.HTTP_201_CREATED,
)
async def afr_revise_case(
    project_id: str = PathParam(...),
    case_id: str = PathParam(...),
    body: CaseCreate = ...,
    user: UserContext = Depends(require_project_capability('analyst')),
    idemp: str = Depends(verify_idempotency_key),
    svc: FlightRecorderService = Depends(_service),
    db: AsyncSession = Depends(get_db_session),
):
    await set_rls_context(db, user.organization_id, project_id)
    return await svc.revise_case(
        project_id, case_id, user.user_id, idemp, body.model_dump(),
    )


@router.get('/afr/cases/{case_id}/bundle', response_model=CaseBundle)
async def afr_export_case_bundle(
    case_id: str = PathParam(...),
    x_project_id: str | None = Header(None, alias='X-Project-Id'),
    user: UserContext = Depends(require_object_capability('analyst')),
    svc: FlightRecorderService = Depends(_service),
    db: AsyncSession = Depends(get_db_session),
):
    if not x_project_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={'code': 'forbidden', 'message': 'project context required'},
        )
    await set_rls_context(db, user.organization_id, x_project_id)
    return await svc.export_case_bundle(case_id, x_project_id)


@router.get('/afr/cases/{case_id}', response_model=Case)
async def afr_get_case(
    case_id: str = PathParam(...),
    x_project_id: str | None = Header(None, alias='X-Project-Id'),
    user: UserContext = Depends(require_object_capability('analyst')),
    svc: FlightRecorderService = Depends(_service),
    db: AsyncSession = Depends(get_db_session),
):
    if not x_project_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={'code': 'forbidden', 'message': 'project context required'},
        )
    await set_rls_context(db, user.organization_id, x_project_id)
    return await svc.get_case(case_id, x_project_id)


@router.post(
    '/projects/{project_id}/afr/replays',
    response_model=Job,
    status_code=status.HTTP_202_ACCEPTED,
)
async def afr_create_replay(
    project_id: str = PathParam(...),
    body: ReplayCreate = ...,
    user: UserContext = Depends(require_project_capability('operator')),
    idemp: str = Depends(verify_idempotency_key),
    svc: FlightRecorderService = Depends(_service),
    db: AsyncSession = Depends(get_db_session),
):
    await set_rls_context(db, user.organization_id, project_id)
    job = await svc.create_replay(project_id, user.user_id, idemp, body.model_dump())
    return Job(**job)


@router.post(
    '/projects/{project_id}/afr/replays:suite',
    response_model=ReplayBatch,
    status_code=status.HTTP_202_ACCEPTED,
)
async def afr_create_replay_suite(
    project_id: str = PathParam(...),
    body: ReplaySuiteCreate = ...,
    user: UserContext = Depends(require_project_capability('operator')),
    idemp: str = Depends(verify_idempotency_key),
    svc: FlightRecorderService = Depends(_service),
    db: AsyncSession = Depends(get_db_session),
):
    await set_rls_context(db, user.organization_id, project_id)
    return await svc.create_replay_suite(
        project_id, user.user_id, idemp, body.model_dump(),
    )


@router.get('/afr/replays/{replay_id}', response_model=ReplayResult)
async def afr_get_replay(
    replay_id: str = PathParam(...),
    x_project_id: str | None = Header(None, alias='X-Project-Id'),
    user: UserContext = Depends(require_object_capability('analyst')),
    svc: FlightRecorderService = Depends(_service),
    db: AsyncSession = Depends(get_db_session),
):
    if not x_project_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={'code': 'forbidden', 'message': 'project context required'},
        )
    await set_rls_context(db, user.organization_id, x_project_id)
    return await svc.get_replay(replay_id, x_project_id)
