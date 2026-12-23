import type {
  Problem,
  RunPage,
  Run,
  EventPage,
  ReplayResult,
  CaseCreate,
  Case,
} from './types'

declare global {
  interface ImportMetaEnv {
    VITE_API_BASE?: string
  }
  interface ImportMeta {
    env: ImportMetaEnv
  }
}

const API_BASE = (import.meta.env.VITE_API_BASE as string | undefined) ?? '/api/v1'

export const IDEMPOTENCY_HEADER = 'Idempotency-Key'

let bearerToken = ''

/** Set the in-memory bearer token used for subsequent requests. */
export function setBearerToken(token: string) {
  bearerToken = token.trim()
}

class AfrApiError extends Error {
  constructor(
    public problem: Problem,
    public status: number,
  ) {
    super(problem.title || 'AfrApiError')
    this.name = 'AfrApiError'
  }
}

function fallbackProblem(status: number, statusText: string, requestId: string): Problem {
  return {
    type: 'about:blank',
    title: statusText || 'Request failed',
    status,
    code: 'invalid',
    detail: statusText || 'Request failed',
    request_id: requestId,
  }
}

function newIdempotencyKey(): string {
  return crypto.randomUUID()
}

interface RequestOptions extends Omit<RequestInit, 'body'> {
  projectId?: string
  idempotencyKey?: string
  json?: unknown
  body?: BodyInit | null
}

async function request(path: string, options: RequestOptions = {}): Promise<Response> {
  const { projectId, idempotencyKey, json, headers, ...init } = options
  const finalHeaders = new Headers(headers)
  if (json !== undefined) {
    finalHeaders.set('Content-Type', 'application/json')
  }
  if (bearerToken) {
    finalHeaders.set('Authorization', `Bearer ${bearerToken}`)
  }
  if (projectId) {
    finalHeaders.set('X-Project-ID', projectId)
  }
  if (idempotencyKey) {
    finalHeaders.set(IDEMPOTENCY_HEADER, idempotencyKey)
  }
  const res = await fetch(`${API_BASE}${path}`, {
    ...init,
    headers: finalHeaders,
    body: json !== undefined ? JSON.stringify(json) : options.body,
  })
  if (!res.ok) {
    let problem = fallbackProblem(
      res.status,
      res.statusText,
      res.headers.get('X-Request-ID') ?? '',
    )
    try {
      const parsed = (await res.json()) as Partial<Problem>
      problem = { ...problem, ...parsed }
    } catch {
      // ignore malformed error bodies
    }
    throw new AfrApiError(problem, res.status)
  }
  return res
}

export { AfrApiError }

function pageQuery(params: { limit?: number; cursor?: string | null }): string {
  const q = new URLSearchParams()
  if (params.limit) q.set('limit', String(params.limit))
  if (params.cursor) q.set('cursor', params.cursor)
  const rendered = q.toString()
  return rendered ? `?${rendered}` : ''
}

export async function listRuns(
  projectId: string,
  params: { limit?: number; cursor?: string | null } = {},
): Promise<RunPage> {
  const res = await request(
    `/projects/${encodeURIComponent(projectId)}/afr/runs${pageQuery(params)}`,
  )
  return (await res.json()) as RunPage
}

export async function getRun(runId: string, projectId: string): Promise<Run> {
  const res = await request(`/afr/runs/${encodeURIComponent(runId)}`, {
    projectId,
  })
  return (await res.json()) as Run
}

export async function listEvents(
  runId: string,
  projectId: string,
  params: { limit?: number; cursor?: string | null } = {},
): Promise<EventPage> {
  const res = await request(
    `/afr/runs/${encodeURIComponent(runId)}/events${pageQuery(params)}`,
    { projectId },
  )
  return (await res.json()) as EventPage
}

export async function getReplay(replayId: string, projectId: string): Promise<ReplayResult> {
  const res = await request(`/afr/replays/${encodeURIComponent(replayId)}`, {
    projectId,
  })
  return (await res.json()) as ReplayResult
}

export async function createCase(
  projectId: string,
  body: CaseCreate,
  idempotencyKey?: string,
): Promise<Case> {
  const res = await request(
    `/projects/${encodeURIComponent(projectId)}/afr/cases`,
    {
      method: 'POST',
      json: body,
      idempotencyKey: idempotencyKey ?? newIdempotencyKey(),
      projectId,
    },
  )
  return (await res.json()) as Case
}
