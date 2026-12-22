export interface Problem {
  type: string
  title: string
  status: number
  code: string
  detail: string
  request_id: string
  field_errors?: Array<{ path: string; code: string }>
}

export interface Page<T> {
  items: T[]
  next_cursor: string | null
}

export interface Run {
  id: string
  project_id: string
  state: 'recording' | 'completed' | 'failed' | 'abandoned'
  revision: number
  event_count: number
  completeness: Array<
    | 'sequence_gap'
    | 'missing_terminal'
    | 'orphan'
    | 'content_not_captured'
    | 'truncated'
  >
  verified_outcome: 'unscored' | 'pass' | 'fail' | 'error'
  created_at: string
}

export type RunPage = Page<Run>

export interface Event {
  schema_version: 'afr-event/1'
  event_id: string
  run_id: string
  producer_id: string
  producer_seq: number
  event_type:
    | 'run.started'
    | 'run.finished'
    | 'model.requested'
    | 'model.responded'
    | 'tool.requested'
    | 'tool.responded'
    | 'tool.failed'
    | 'capture.dropped'
    | 'approval.decided'
  observed_at: string
  capture_policy_id: string
  parent_event_id: string | null
  payload: Record<string, unknown>
}

export type EventPage = Page<Event>

export type CheckKind = 'json_equals' | 'forbidden_tool' | 'mock_state_equals'

export interface Check {
  kind: CheckKind
  path: string
  expected: unknown
}

export type CaseMode = 'visual' | 'recorded'

export interface CaseCreate {
  run_id: string
  run_revision: number
  name: string
  mode: CaseMode
  checks: Check[]
  fixture_artifact_ids: string[]
}

export interface Case {
  id: string
  project_id: string
  schema_version: 'afr-case/1'
  version: number
  manifest_sha256: string
  definition: CaseCreate
  created_at: string
}

export type CasePage = Page<Case>

export interface ReplayResult {
  id: string
  job_id: string
  case_id: string
  state: 'pass' | 'fail' | 'error' | 'unscored'
  network_calls: 0
  checks: Array<{
    index: number
    outcome: 'pass' | 'fail' | 'error'
    reason: string
  }>
  manifest_sha256: string
}

export interface Job {
  id: string
  project_id: string
  kind: string
  state:
    | 'queued'
    | 'leased'
    | 'running'
    | 'cancel_requested'
    | 'succeeded'
    | 'failed'
    | 'timed_out'
    | 'cancelled'
    | 'failed_unknown_effect'
  attempt: number
  revision: number
  created_at: string
  result_id: string | null
  error_code: string | null
}
