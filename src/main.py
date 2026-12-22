'''FastAPI Application Entrypoint for Agent Flight Recorder.'''
import logging
import uuid
from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException
import asyncpg

from src.core.config import settings
from src.api.foundation import router as foundation_router
from src.api.afr import router as domain_router

logger = logging.getLogger('afr.api')

app = FastAPI(
    title='Agent Flight Recorder',
    description=(
        'Deterministic black-box recording, run inspection, side-effect sandboxing, '
        'and trace-to-regression test generator for autonomous AI agents.'
    ),
    version='0.2.0',
    docs_url='/docs',
    redoc_url='/redoc',
    openapi_url='/openapi.json',
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=['*'],
    allow_headers=['*'],
)

PROBLEM_CODES = {
    400: 'invalid',
    401: 'unauthenticated',
    403: 'forbidden',
    404: 'not_found',
    409: 'conflict',
    412: 'precondition_failed',
    413: 'too_large',
    415: 'unsupported_media',
    422: 'invalid',
    428: 'precondition_failed',
    429: 'quota',
    503: 'unavailable',
}
VALID_PROBLEM_CODES = {
    'invalid', 'unauthenticated', 'forbidden', 'not_found', 'conflict',
    'precondition_failed', 'too_large', 'unsupported_media', 'quota',
    'unavailable', 'mode_disabled',
}


@app.middleware('http')
async def request_id_middleware(request: Request, call_next):
    request_id = str(uuid.uuid4())
    request.state.request_id = request_id
    response = await call_next(request)
    response.headers['X-Request-ID'] = request_id
    return response


def _problem(
    request: Request,
    status_code: int,
    code: str,
    title: str,
    detail: str,
    field_errors: list[dict[str, str]] | None = None,
):
    request_id = getattr(request.state, 'request_id', None) or str(uuid.uuid4())
    content: dict[str, Any] = {
        'type': 'https://datatracker.ietf.org/doc/html/rfc7807',
        'title': title,
        'status': status_code,
        'code': code if code in VALID_PROBLEM_CODES else PROBLEM_CODES.get(status_code, 'invalid'),
        'detail': str(detail)[:1000],
        'request_id': request_id,
    }
    if field_errors:
        content['field_errors'] = field_errors
    return JSONResponse(
        status_code=status_code,
        content=content,
        media_type='application/problem+json',
    )


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    code = PROBLEM_CODES.get(exc.status_code, 'invalid')
    message: Any = exc.detail
    if isinstance(exc.detail, dict):
        detail_code = exc.detail.get('code')
        if isinstance(detail_code, str) and detail_code in VALID_PROBLEM_CODES:
            code = detail_code
        message = exc.detail.get('message') or exc.detail.get('detail') or exc.detail
    try:
        title = HTTPStatus(exc.status_code).phrase
    except ValueError:
        title = 'Error'
    if not isinstance(message, str):
        message = str(message)
    return JSONResponse(
        status_code=exc.status_code,
        content={
            'type': 'https://datatracker.ietf.org/doc/html/rfc7807',
            'title': title,
            'status': exc.status_code,
            'code': code,
            'detail': message[:1000],
            'request_id': getattr(request.state, 'request_id', None) or str(uuid.uuid4()),
        },
        media_type='application/problem+json',
        headers=exc.headers,
    )


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    field_errors = []
    for err in exc.errors():
        location = '.'.join(str(part) for part in err.get('loc', ()))
        field_errors.append({
            'path': location,
            'code': str(err.get('type', 'invalid')),
        })
    return _problem(
        request, 422, 'invalid',
        'Unprocessable Entity', 'Request validation failed', field_errors,
    )


@app.exception_handler(SQLAlchemyError)
async def database_error_handler(request: Request, exc: SQLAlchemyError):
    logger.error('Database error [request_id=%s]: %s', getattr(request.state, 'request_id', None), type(exc).__name__)
    return _problem(
        request, status.HTTP_503_SERVICE_UNAVAILABLE, 'unavailable',
        'Service Unavailable', 'The database is temporarily unavailable.',
    )


@app.exception_handler(OSError)
async def connection_error_handler(request: Request, exc: OSError):
    logger.error('Connection error [request_id=%s]: %s', getattr(request.state, 'request_id', None), type(exc).__name__)
    return _problem(
        request, status.HTTP_503_SERVICE_UNAVAILABLE, 'unavailable',
        'Service Unavailable', 'A required backend connection is temporarily unavailable.',
    )


@app.exception_handler(asyncpg.PostgresError)
async def postgres_error_handler(request: Request, exc: asyncpg.PostgresError):
    logger.error('Postgres error [request_id=%s]: %s', getattr(request.state, 'request_id', None), type(exc).__name__)
    return _problem(
        request, status.HTTP_503_SERVICE_UNAVAILABLE, 'unavailable',
        'Service Unavailable', 'The database is temporarily unavailable.',
    )


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    error_id = str(uuid.uuid4())
    logger.error(
        'Unhandled error [error_id=%s][request_id=%s]',
        error_id, getattr(request.state, 'request_id', None),
    )
    return _problem(
        request, status.HTTP_500_INTERNAL_SERVER_ERROR, 'unavailable',
        'Internal Server Error', 'An unexpected internal error occurred. Reference ID: ' + error_id,
    )


app.include_router(foundation_router, prefix='/api/v1', tags=['Foundation'])
app.include_router(domain_router, prefix='/api/v1', tags=['AFR Domain'])


@app.get('/healthz', tags=['Health'])
async def healthz():
    '''Service liveness probe.'''
    return {
        'status': 'pass',
        'service': 'agent-flight-recorder',
        'version': '0.2.0',
    }


@app.get('/', tags=['Root'])
async def root():
    return {
        'message': 'Welcome to Agent Flight Recorder API',
        'docs': '/docs',
        'health': '/healthz',
    }
