import {
  createContext,
  useContext,
  useEffect,
  useRef,
  useState,
  type CSSProperties,
  type FormEvent,
  type ReactNode,
} from 'react'
import {
  BrowserRouter,
  Routes,
  Route,
  Link,
  useLocation,
  useNavigate,
  useParams,
} from 'react-router-dom'
import {
  listRuns,
  getRun,
  listEvents,
  getReplay,
  createCase,
  setBearerToken,
  AfrApiError,
} from './api'
import type {
  Run,
  Event,
  CaseCreate,
  Case,
  Check,
  CaseMode,
  Problem,
  ReplayResult,
} from './types'

interface ApiContextValue {
  token: string
  setToken: (value: string) => void
}

const ApiContext = createContext<ApiContextValue>({
  token: '',
  setToken: () => {},
})

function useApi() {
  return useContext(ApiContext)
}

function toProblem(err: unknown): Problem {
  if (err instanceof AfrApiError) return err.problem
  return {
    type: 'about:blank',
    title: 'Request failed',
    status: 0,
    code: 'invalid',
    detail: err instanceof Error ? err.message : String(err),
    request_id: '',
  }
}

function projectQuery(
  projectId: string,
  extra: Record<string, string | null | undefined> = {},
): string {
  const q = new URLSearchParams()
  if (projectId) q.set('project_id', projectId)
  Object.entries(extra).forEach(([key, value]) => {
    if (value) q.set(key, value)
  })
  const rendered = q.toString()
  return rendered ? `?${rendered}` : ''
}

function ProblemBanner({ problem }: { problem: Problem }) {
  return (
    <div role="alert" style={problemStyle}>
      <h3 style={titleStyle}>{problem.title}</h3>
      <p style={detailStyle}>{problem.detail ?? problem.title}</p>
      <p style={instanceStyle}>
        code: {problem.code}
        {problem.request_id ? ` · request_id: ${problem.request_id}` : ''}
      </p>
    </div>
  )
}

const problemStyle = {
  padding: 16,
  margin: '16px 0',
  border: '1px solid #b91c1c',
  background: '#fef2f2',
  color: '#7f1d1d',
  borderRadius: 8,
}
const titleStyle = { margin: 0, fontSize: 16, fontWeight: 600 }
const detailStyle = { margin: '6px 0 0', fontSize: 14 }
const instanceStyle = { margin: '4px 0 0', fontSize: 12, color: '#991b1b' }

function stateBadge(state: string) {
  const color =
    state === 'succeeded' || state === 'pass' || state === 'completed'
      ? '#15803d'
      : state === 'failed' || state === 'error' || state === 'fail' || state === 'abandoned'
        ? '#b91c1c'
        : state === 'running' || state === 'leased'
          ? '#b45309'
          : '#334155'
  return (
    <span
      style={{
        display: 'inline-block',
        padding: '2px 8px',
        borderRadius: 999,
        fontSize: 12,
        fontWeight: 600,
        color: '#fff',
        background: color,
      }}
    >
      {state}
    </span>
  )
}

function ApiProvider({ children }: { children: ReactNode }) {
  const [token, setTokenState] = useState('')
  const setToken = (value: string) => {
    setBearerToken(value)
    setTokenState(value)
  }
  return (
    <ApiContext.Provider value={{ token, setToken }}>
      {children}
    </ApiContext.Provider>
  )
}

function ApiControls() {
  const { token, setToken } = useApi()
  const location = useLocation()
  const navigate = useNavigate()
  const params = new URLSearchParams(location.search)
  const [projectDraft, setProjectDraft] = useState(params.get('project_id') ?? '')
  const [tokenDraft, setTokenDraft] = useState(token)

  useEffect(() => {
    setProjectDraft(new URLSearchParams(location.search).get('project_id') ?? '')
  }, [location.search])

  const applyProject = (event: FormEvent) => {
    event.preventDefault()
    const next = new URLSearchParams(location.search)
    const trimmed = projectDraft.trim()
    if (trimmed) next.set('project_id', trimmed)
    else next.delete('project_id')
    next.delete('cursor')
    navigate({ pathname: location.pathname, search: next.toString() })
  }

  return (
    <div style={controlsStyle}>
      <form onSubmit={applyProject} style={controlRowStyle}>
        <label style={labelStyle} htmlFor="project-id">
          Project ID
        </label>
        <input
          id="project-id"
          style={controlInputStyle}
          placeholder="project UUID"
          value={projectDraft}
          onChange={(e) => setProjectDraft(e.target.value)}
        />
        <button style={smallButtonStyle} type="submit">
          Use project
        </button>
      </form>
      <form
        onSubmit={(event) => {
          event.preventDefault()
          setToken(tokenDraft)
        }}
        style={controlRowStyle}
      >
        <label style={labelStyle} htmlFor="api-token">
          Bearer token (memory only)
        </label>
        <input
          id="api-token"
          style={controlInputStyle}
          type="password"
          placeholder="OIDC access token"
          autoComplete="off"
          value={tokenDraft}
          onChange={(e) => setTokenDraft(e.target.value)}
        />
        <button style={smallButtonStyle} type="submit">
          Use token
        </button>
      </form>
    </div>
  )
}

const controlsStyle: CSSProperties = {
  display: 'flex',
  flexWrap: 'wrap',
  gap: 12,
  alignItems: 'center',
  padding: '10px 24px',
  borderBottom: '1px solid #cbd5e1',
  background: '#f8fafc',
  fontFamily: 'system-ui, sans-serif',
  fontSize: 13,
}
const controlRowStyle = { display: 'flex', gap: 8, alignItems: 'center' }
const controlInputStyle = {
  padding: '4px 8px',
  fontSize: 13,
  border: '1px solid #cbd5e1',
  borderRadius: 6,
  width: 260,
}
const smallButtonStyle = {
  padding: '4px 10px',
  fontSize: 13,
  fontWeight: 600,
  color: '#fff',
  background: '#2563eb',
  border: 'none',
  borderRadius: 6,
  cursor: 'pointer',
}

function RunsList() {
  const { token } = useApi()
  const location = useLocation()
  const params = new URLSearchParams(location.search)
  const projectId = params.get('project_id') ?? ''
  const cursor = params.get('cursor')
  const [runs, setRuns] = useState<Run[]>([])
  const [nextCursor, setNextCursor] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<Problem | null>(null)

  useEffect(() => {
    if (!projectId) {
      setRuns([])
      setNextCursor(null)
      setError(null)
      setLoading(false)
      return
    }
    let active = true
    setLoading(true)
    listRuns(projectId, { limit: 50, cursor })
      .then((page) => {
        if (!active) return
        setRuns(page.items)
        setNextCursor(page.next_cursor)
        setError(null)
      })
      .catch((err: unknown) => {
        if (active) setError(toProblem(err))
      })
      .finally(() => {
        if (active) setLoading(false)
      })
    return () => {
      active = false
    }
  }, [projectId, cursor, token])

  return (
    <div style={pageStyle}>
      <nav style={navStyle}>
        <Link to={{ pathname: '/afr/runs', search: projectQuery(projectId) }} style={linkStyle}>
          Runs
        </Link>{' '}
        <Link
          to={{ pathname: '/afr/cases/new', search: projectQuery(projectId) }}
          style={linkStyle}
        >
          New case
        </Link>{' '}
        <span style={{ color: '#64748b', fontSize: 13 }}>
          Replay: /afr/replays/:id
        </span>
      </nav>
      <h1 style={h1Style}>Flight runs</h1>
      <p style={hintStyle}>
        Project filter:{' '}
        <code>{projectId || 'set ?project_id=<uuid> or use the Project ID field above'}</code>
      </p>
      {!projectId && <p style={emptyStyle}>Enter a project ID to load runs.</p>}
      {error && <ProblemBanner problem={error} />}
      {loading && <p>Loading runs…</p>}
      {!loading && projectId && !error && (
        <>
          <table style={tableStyle}>
            <thead>
              <tr>
                <th style={thStyle}>Run ID</th>
                <th style={thStyle}>State</th>
                <th style={thStyle}>Outcome</th>
                <th style={thStyle}>Completeness</th>
                <th style={thStyle}>Events</th>
                <th style={thStyle}>Created</th>
              </tr>
            </thead>
            <tbody>
              {runs.map((run) => (
                <tr key={run.id} style={trStyle}>
                  <td style={tdStyle}>
                    <Link
                      to={{
                        pathname: `/afr/runs/${run.id}`,
                        search: projectQuery(projectId),
                      }}
                      style={cellLinkStyle}
                    >
                      {run.id}
                    </Link>
                  </td>
                  <td style={tdStyle}>{stateBadge(run.state)}</td>
                  <td style={tdStyle}>{run.verified_outcome}</td>
                  <td style={tdStyle}>
                    {run.completeness.length > 0 ? run.completeness.join(', ') : 'complete'}
                  </td>
                  <td style={tdStyle}>{run.event_count}</td>
                  <td style={tdStyle}>{new Date(run.created_at).toISOString()}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {runs.length === 0 && <p style={emptyStyle}>No runs yet.</p>}
          <div style={pagerStyle}>
            {cursor && (
              <Link
                to={{ pathname: '/afr/runs', search: projectQuery(projectId) }}
                style={linkStyle}
              >
                &larr; First page
              </Link>
            )}
            {nextCursor && (
              <Link
                to={{
                  pathname: '/afr/runs',
                  search: projectQuery(projectId, { cursor: nextCursor }),
                }}
                style={linkStyle}
              >
                Next page &rarr;
              </Link>
            )}
          </div>
        </>
      )}
    </div>
  )
}

const pageStyle = { fontFamily: 'system-ui, sans-serif', maxWidth: 1080, margin: '0 auto', padding: 24 }
const navStyle = { marginBottom: 20, paddingBottom: 12, borderBottom: '1px solid #e2e8f0' }
const linkStyle = {
  textDecoration: 'none',
  color: '#2563eb',
  marginRight: 16,
  fontWeight: 500,
}
const h1Style = { margin: '0 0 8px', fontSize: 24 }
const hintStyle = { color: '#64748b', fontSize: 14, marginBottom: 16 }
const tableStyle: CSSProperties = { width: '100%', borderCollapse: 'collapse' }
const thStyle: CSSProperties = {
  textAlign: 'left',
  padding: '8px 10px',
  borderBottom: '1px solid #e2e8f0',
  fontSize: 13,
  color: '#475569',
}
const trStyle = { borderBottom: '1px solid #f1f5f9' }
const tdStyle = { padding: '8px 10px', fontSize: 14, verticalAlign: 'top' }
const cellLinkStyle = { color: '#2563eb', textDecoration: 'none' }
const emptyStyle = { color: '#64748b', marginTop: 16 }
const pagerStyle = { display: 'flex', gap: 16, marginTop: 16 }

function RunDetail() {
  const { run_id } = useParams<{ run_id: string }>()
  const { token } = useApi()
  const location = useLocation()
  const params = new URLSearchParams(location.search)
  const projectId = params.get('project_id') ?? ''
  const cursor = params.get('cursor')
  const [run, setRun] = useState<Run | null>(null)
  const [events, setEvents] = useState<Event[]>([])
  const [nextCursor, setNextCursor] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<Problem | null>(null)

  useEffect(() => {
    if (!run_id || !projectId) {
      setRun(null)
      setEvents([])
      setNextCursor(null)
      setError(null)
      setLoading(false)
      return
    }
    let active = true
    setLoading(true)
    Promise.all([
      getRun(run_id, projectId),
      listEvents(run_id, projectId, { limit: 50, cursor }),
    ])
      .then(([runData, eventPage]) => {
        if (!active) return
        setRun(runData)
        setEvents(eventPage.items)
        setNextCursor(eventPage.next_cursor)
        setError(null)
      })
      .catch((err: unknown) => {
        if (active) setError(toProblem(err))
      })
      .finally(() => {
        if (active) setLoading(false)
      })
    return () => {
      active = false
    }
  }, [run_id, projectId, cursor, token])

  return (
    <div style={pageStyle}>
      <Link to={{ pathname: '/afr/runs', search: projectQuery(projectId) }} style={linkStyle}>
        &larr; Runs
      </Link>
      {!projectId && (
        <p style={emptyStyle}>Set ?project_id=&lt;uuid&gt; or use the Project ID field above.</p>
      )}
      {error && <ProblemBanner problem={error} />}
      {loading && <p>Loading run…</p>}
      {!loading && run && (
        <>
          <h1 style={h1Style}>Run {run.id}</h1>
          <div style={metaRowStyle}>
            <span style={metaLabelStyle}>Project:</span>{' '}
            <span style={metaValueStyle}>{run.project_id}</span>{' '}
            <span style={metaLabelStyle}>State:</span>{' '}
            {stateBadge(run.state)}{' '}
            <span style={metaLabelStyle}>Revision:</span>{' '}
            <span style={metaValueStyle}>{run.revision}</span>{' '}
            <span style={metaLabelStyle}>Events:</span>{' '}
            <span style={metaValueStyle}>{run.event_count}</span>{' '}
            <span style={metaLabelStyle}>Outcome:</span>{' '}
            <span style={metaValueStyle}>{run.verified_outcome}</span>{' '}
            <span style={metaLabelStyle}>Completeness:</span>{' '}
            <span style={metaValueStyle}>
              {run.completeness.length > 0 ? run.completeness.join(', ') : 'complete'}
            </span>{' '}
            <span style={metaLabelStyle}>Created:</span>{' '}
            <span style={metaValueStyle}>{new Date(run.created_at).toISOString()}</span>
          </div>
          <p style={hintStyle}>
            <Link
              to={{
                pathname: '/afr/cases/new',
                search: projectQuery(projectId, {
                  run_id: run.id,
                  run_revision: String(run.revision),
                }),
              }}
              style={linkStyle}
            >
              Freeze regression case
            </Link>
          </p>
          <table style={tableStyle}>
            <thead>
              <tr>
                <th style={thStyle}>Seq</th>
                <th style={thStyle}>Producer</th>
                <th style={thStyle}>Event type</th>
                <th style={thStyle}>Observed</th>
                <th style={thStyle}>Capture policy</th>
                <th style={thStyle}>Payload</th>
              </tr>
            </thead>
            <tbody>
              {events.map((ev) => (
                <tr key={ev.event_id} style={trStyle}>
                  <td style={tdStyle}>{ev.producer_seq}</td>
                  <td style={tdStyle}>{ev.producer_id}</td>
                  <td style={{ ...tdStyle, fontFamily: 'monospace', fontSize: 13 }}>
                    {ev.event_type}
                  </td>
                  <td style={tdStyle}>{new Date(ev.observed_at).toISOString()}</td>
                  <td style={{ ...tdStyle, fontFamily: 'monospace', fontSize: 12 }}>
                    {ev.capture_policy_id}
                  </td>
                  <td style={tdStyle}>
                    <pre style={metaPreStyle}>{JSON.stringify(ev.payload, null, 2)}</pre>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {events.length === 0 && <p style={emptyStyle}>No events yet.</p>}
          <div style={pagerStyle}>
            {cursor && (
              <Link
                to={{
                  pathname: `/afr/runs/${run.id}`,
                  search: projectQuery(projectId),
                }}
                style={linkStyle}
              >
                &larr; First page
              </Link>
            )}
            {nextCursor && (
              <Link
                to={{
                  pathname: `/afr/runs/${run.id}`,
                  search: projectQuery(projectId, { cursor: nextCursor }),
                }}
                style={linkStyle}
              >
                Next page &rarr;
              </Link>
            )}
          </div>
        </>
      )}
    </div>
  )
}

const metaRowStyle: CSSProperties = {
  display: 'flex',
  gap: 16,
  flexWrap: 'wrap',
  marginBottom: 16,
  fontSize: 14,
  color: '#475569',
}
const metaLabelStyle = { fontWeight: 600 }
const metaValueStyle = { fontWeight: 500 }
const metaPreStyle = {
  margin: 0,
  padding: 8,
  background: '#f8fafc',
  border: '1px solid #e2e8f0',
  borderRadius: 6,
  fontSize: 12,
  overflow: 'auto',
  maxHeight: 240,
}

function CaseForm() {
  const { token } = useApi()
  const location = useLocation()
  const initialParams = new URLSearchParams(location.search)
  const [projectId, setProjectId] = useState(initialParams.get('project_id') ?? '')
  const [runId, setRunId] = useState(initialParams.get('run_id') ?? '')
  const [runRevision, setRunRevision] = useState(
    initialParams.get('run_revision') ?? '1',
  )
  const [name, setName] = useState('')
  const [mode, setMode] = useState<CaseMode>('recorded')
  const [checksText, setChecksText] = useState(
    '[\n  {"kind": "json_equals", "path": "/ok", "expected": true}\n]',
  )
  const [fixtureText, setFixtureText] = useState('')
  const [checksError, setChecksError] = useState<string | null>(null)
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<Problem | null>(null)
  const [created, setCreated] = useState<Case | null>(null)
  const idempotencyKeyRef = useRef<string | null>(null)

  const resetIdempotencyKey = () => {
    idempotencyKeyRef.current = null
  }

  const handleSubmit = async (event: FormEvent) => {
    event.preventDefault()
    setError(null)
    setCreated(null)
    let checks: Check[]
    try {
      const parsed = JSON.parse(checksText) as unknown
      if (!Array.isArray(parsed) || parsed.length === 0) {
        throw new Error('checks must be a non-empty JSON array')
      }
      checks = parsed as Check[]
      setChecksError(null)
    } catch (err: unknown) {
      setChecksError(err instanceof Error ? err.message : 'invalid checks JSON')
      return
    }
    const revision = Number(runRevision)
    if (!Number.isInteger(revision) || revision < 1) {
      setError({
        type: 'about:blank',
        title: 'Invalid run revision',
        status: 0,
        code: 'invalid',
        detail: 'run_revision must be a positive integer',
        request_id: '',
      })
      return
    }
    const body: CaseCreate = {
      run_id: runId.trim(),
      run_revision: revision,
      name: name.trim(),
      mode,
      checks,
      fixture_artifact_ids: fixtureText
        .split(',')
        .map((s) => s.trim())
        .filter(Boolean),
    }
    const key = idempotencyKeyRef.current ?? crypto.randomUUID()
    idempotencyKeyRef.current = key
    setSubmitting(true)
    try {
      const caze = await createCase(projectId.trim(), body, key)
      idempotencyKeyRef.current = null
      setCreated(caze)
    } catch (err: unknown) {
      setError(toProblem(err))
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div style={pageStyle}>
      <Link to={{ pathname: '/afr/runs', search: projectQuery(projectId) }} style={linkStyle}>
        &larr; Runs
      </Link>
      <h1 style={h1Style}>Create frozen case</h1>
      {error && <ProblemBanner problem={error} />}
      {created && (
        <div style={okStyle}>
          <strong>Case frozen:</strong> {created.id}&nbsp;·&nbsp;version{' '}
          {created.version}&nbsp;·&nbsp;manifest{' '}
          <code style={codeStyle}>{created.manifest_sha256}</code>
        </div>
      )}
      <form onSubmit={handleSubmit} style={formStyle}>
        <fieldset disabled={submitting} style={fieldsetStyle}>
          <div style={fieldRowStyle}>
            <label style={labelStyle} htmlFor="case-project">
              project_id
            </label>
            <input
              id="case-project"
              style={inputStyle}
              placeholder="project UUID"
              required
              value={projectId}
              onChange={(e) => {
                resetIdempotencyKey()
                setProjectId(e.target.value)
              }}
            />
          </div>
          <div style={fieldRowStyle}>
            <label style={labelStyle} htmlFor="case-run">
              run_id
            </label>
            <input
              id="case-run"
              style={inputStyle}
              placeholder="run UUID from /afr/runs"
              required
              value={runId}
              onChange={(e) => {
                resetIdempotencyKey()
                setRunId(e.target.value)
              }}
            />
          </div>
          <div style={fieldRowStyle}>
            <label style={labelStyle} htmlFor="case-revision">
              run_revision
            </label>
            <input
              id="case-revision"
              style={inputStyle}
              type="number"
              min={1}
              required
              value={runRevision}
              onChange={(e) => {
                resetIdempotencyKey()
                setRunRevision(e.target.value)
              }}
            />
          </div>
          <div style={fieldRowStyle}>
            <label style={labelStyle} htmlFor="case-name">
              name
            </label>
            <input
              id="case-name"
              style={inputStyle}
              placeholder="case name"
              required
              maxLength={120}
              value={name}
              onChange={(e) => {
                resetIdempotencyKey()
                setName(e.target.value)
              }}
            />
          </div>
          <div style={fieldRowStyle}>
            <label style={labelStyle} htmlFor="case-mode">
              mode
            </label>
            <select
              id="case-mode"
              style={inputStyle}
              value={mode}
              onChange={(e) => {
                resetIdempotencyKey()
                setMode(e.target.value as CaseMode)
              }}
            >
              <option value="recorded">recorded</option>
              <option value="visual">visual</option>
            </select>
          </div>
          <div style={fieldRowStyle}>
            <label style={labelStyle} htmlFor="case-checks">
              checks (JSON array)
            </label>
            <textarea
              id="case-checks"
              style={textareaStyle}
              required
              value={checksText}
              onChange={(e) => {
                resetIdempotencyKey()
                setChecksText(e.target.value)
              }}
            />
            {checksError && <span style={fieldErrorStyle}>{checksError}</span>}
          </div>
          <div style={fieldRowStyle}>
            <label style={labelStyle} htmlFor="case-fixtures">
              fixture_artifact_ids (comma-separated artifact UUIDs)
            </label>
            <input
              id="case-fixtures"
              style={inputStyle}
              placeholder="artifact-1, artifact-2"
              value={fixtureText}
              onChange={(e) => {
                resetIdempotencyKey()
                setFixtureText(e.target.value)
              }}
            />
          </div>
          <button style={buttonStyle} type="submit" disabled={submitting || !token}>
            {submitting ? 'Freezing…' : 'Freeze case'}
          </button>
        </fieldset>
      </form>
    </div>
  )
}

const codeStyle = { background: '#f1f5f9', padding: '1px 6px', borderRadius: 4 }
const okStyle = {
  padding: 12,
  margin: '16px 0',
  border: '1px solid #86efac',
  background: '#ecfdf5',
  color: '#065f46',
  borderRadius: 6,
}
const formStyle: CSSProperties = {
  marginTop: 16,
  display: 'flex',
  flexDirection: 'column',
  gap: 12,
}
const fieldsetStyle: CSSProperties = {
  display: 'flex',
  flexDirection: 'column',
  gap: 12,
  border: 'none',
  padding: 0,
  margin: 0,
}
const fieldRowStyle: CSSProperties = {
  display: 'flex',
  flexDirection: 'column',
  gap: 4,
}
const labelStyle = { fontSize: 13, fontWeight: 600, color: '#334155' }
const fieldErrorStyle = { fontSize: 12, color: '#b91c1c' }
const inputStyle = {
  padding: '6px 10px',
  fontSize: 14,
  border: '1px solid #cbd5e1',
  borderRadius: 6,
  width: 'min(100%, 420px)',
}
const textareaStyle = {
  padding: '6px 10px',
  fontSize: 13,
  fontFamily: 'ui-monospace, monospace',
  border: '1px solid #cbd5e1',
  borderRadius: 6,
  width: 'min(100%, 700px)',
  height: 160,
}
const buttonStyle = {
  padding: '8px 16px',
  fontSize: 14,
  fontWeight: 600,
  color: '#fff',
  background: '#2563eb',
  border: 'none',
  borderRadius: 6,
  cursor: 'pointer',
  width: 'fit-content',
}

function ReplayDetail() {
  const { id } = useParams<{ id: string }>()
  const { token } = useApi()
  const location = useLocation()
  const params = new URLSearchParams(location.search)
  const projectId = params.get('project_id') ?? ''
  const [replay, setReplay] = useState<ReplayResult | null>(null)
  const [pending, setPending] = useState(false)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<Problem | null>(null)

  useEffect(() => {
    if (!id || !projectId) {
      setReplay(null)
      setPending(false)
      setError(null)
      setLoading(false)
      return
    }
    let active = true
    setLoading(true)
    getReplay(id, projectId)
      .then((data) => {
        if (!active) return
        setReplay(data)
        setPending(false)
        setError(null)
      })
      .catch((err: unknown) => {
        if (!active) return
        if (err instanceof AfrApiError && err.problem.status === 409) {
          setReplay(null)
          setPending(true)
          setError(null)
          return
        }
        setPending(false)
        setError(toProblem(err))
      })
      .finally(() => {
        if (active) setLoading(false)
      })
    return () => {
      active = false
    }
  }, [id, projectId, token])

  return (
    <div style={pageStyle}>
      <Link to={{ pathname: '/afr/runs', search: projectQuery(projectId) }} style={linkStyle}>
        &larr; Runs
      </Link>
      {!projectId && (
        <p style={emptyStyle}>Set ?project_id=&lt;uuid&gt; or use the Project ID field above.</p>
      )}
      {error && <ProblemBanner problem={error} />}
      {loading && <p>Loading replay…</p>}
      {!loading && pending && (
        <p style={hintStyle}>
          Replay is not terminal yet (409). Refresh later for the persisted result.
        </p>
      )}
      {!loading && replay && (
        <>
          <h1 style={h1Style}>Replay {replay.id}</h1>
          <div style={metaRowStyle}>
            <span style={metaLabelStyle}>Case:</span>{' '}
            <span style={metaValueStyle}>{replay.case_id}</span>{' '}
            <span style={metaLabelStyle}>Job:</span>{' '}
            <span style={metaValueStyle}>{replay.job_id}</span>{' '}
            <span style={metaLabelStyle}>State:</span>{' '}
            {stateBadge(replay.state)}{' '}
            <span style={metaLabelStyle}>Network calls:</span>{' '}
            <span style={metaValueStyle}>{replay.network_calls}</span>{' '}
            <span style={metaLabelStyle}>Checks:</span>{' '}
            <span style={metaValueStyle}>
              {replay.checks.filter((c) => c.outcome === 'pass').length} /{' '}
              {replay.checks.length} passed
            </span>{' '}
            <span style={metaLabelStyle}>Manifest:</span>{' '}
            <code style={codeStyle}>{replay.manifest_sha256}</code>
          </div>
          <table style={tableStyle}>
            <thead>
              <tr>
                <th style={thStyle}>#</th>
                <th style={thStyle}>Outcome</th>
                <th style={thStyle}>Reason</th>
              </tr>
            </thead>
            <tbody>
              {replay.checks.map((check) => (
                <tr key={check.index} style={trStyle}>
                  <td style={tdStyle}>{check.index}</td>
                  <td style={tdStyle}>{stateBadge(check.outcome)}</td>
                  <td style={tdStyle}>{check.reason}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
    </div>
  )
}

export default function App() {
  return (
    <BrowserRouter>
      <ApiProvider>
        <ApiControls />
        <Routes>
          <Route path="/" element={<Link to="/afr/runs">Go to runs</Link>} />
          <Route path="/afr/runs" element={<RunsList />} />
          <Route path="/afr/runs/:run_id" element={<RunDetail />} />
          <Route path="/afr/cases/new" element={<CaseForm />} />
          <Route path="/afr/replays/:id" element={<ReplayDetail />} />
        </Routes>
      </ApiProvider>
    </BrowserRouter>
  )
}
