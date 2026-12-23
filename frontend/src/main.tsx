import React, { useEffect, useMemo, useState } from 'react'
import { createRoot } from 'react-dom/client'
import './style.css'

type ShortRun = {
  id: string
  group_id: string
  parent: string | null
  policy: string
  outcome: string | null
  status: string
  created: string
  scenario?: string
  mode?: string
  series?: string
  code_hash?: string
  reason?: string | null
}
type Note = {
  id: string
  summary: string
  source_commit: string
  source_run_id: string
  author_role: string
  dependencies: { path: string; sha256: string }[]
}
type Metrics = {
  model_calls: number
  tool_calls: number
  file_reads: number
  retries: number
  proactive_waits: number
  backoff_ms: number
  retry_wait_ms: number
  proactive_wait_ms: number
  http_ms: number
  unclassified_ms: number | null
  timing_overrun_ms: number | null
  active_ms: number | null
  elapsed_ms: number | null
  input_tokens: number | null
  output_tokens: number | null
  settled_micro_usd: number
  micro_usd: number | null
  m1_exposed: boolean
}
type Decision = { checkpoint: string; included: boolean; decision: string; reason: string }
type RoleStats = {
  requests: number
  http_ms: number
  retry_wait_ms: number
  proactive_wait_ms: number
  input_tokens: number
  output_tokens: number
  cost_micro_usd: number
  tools: number
  reads: number
}
type RecordingEvent = {
  kind: string
  sequence: number
  time: string
  data: {
    decisions?: Decision[]
    role?: string
    name?: string
    included?: string[]
    path?: string
    attempt?: number
    turn?: number
    wait_ms?: number
    actual_wait_ms?: number
    planned_wait_ms?: number
    elapsed_ms?: number
    input?: number
    output?: number
    verdict?: string
    reason?: string
    checks?: Record<string, string>
  }
}
type ProvenanceItem = {
  id: string
  author: string
  source_commit: string
  source_run_id: string
  target_commit: string
  topic: string
  status: string
  included: boolean
  reason: string
  dependencies: { path: string; sha256: string }[]
  invalidating_commits: {
    commit: string
    author: string
    date: string
    subject: string
    files: { status: string; path: string }[]
  }[]
}
type ConversationItem = { role: string; conversation_id: string }
type PaginationTrial = {
  run_id: string
  series: string
  policy: string
  status: string
  trace_id: string | null
  conversation_id: string | null
  included_ids: string[]
  m1_api_exposed: boolean
  model_calls: number
  file_reads: number
  read_paths?: string[]
  read_spec?: boolean
  read_server?: boolean
  repeated_reads: number
  patches: string[]
  incorrect_patches: number
  checks: Record<string, string | boolean>
  input_tokens: number
  output_tokens: number
  settled_micro_usd: number
  retries: number
  backoff_ms: number
  wall_ms: number
  active_ms: number
  reviewer_verdict?: string | null
  reviewer_note?: string
}
type NegativeControl = Record<string, { target_commit: string; included_ids: string[]; decisions: Decision[] }>
type SnapshotBundle = {
  runs: ShortRun[]
  recordings: Record<string, Recording>
  lineages: Record<string, Graph>
  pagination?: PaginationTrial[]
  negative_control_C?: NegativeControl
}
type Recording = {
  recorded: boolean
  id: string
  group_id: string
  parent_run_id: string | null
  policy: string
  excluded_checkpoint_id: string | null
  status: string
  outcome: string | null
  series: string
  trace_id: string | null
  conversations?: ConversationItem[]
  provenance?: ProvenanceItem[]
  included_ids: string[]
  manifest: {
    fixture: string
    series_id: string
    scenario: string
    mode: string
    target_commit: string
    implementation_digest: string
    model_id: string
    candidate_ids: string[]
    notes: Note[]
    limits: Record<string, number>
  }
  phases: {
    trace_id: string | null
    handoff_decisions: Decision[]
    roles: Record<string, RoleStats>
    retry_wait_ms: number
    proactive_wait_ms: number
    deliberate_wait_ms: number
    has_separate_waits: boolean
    included_ids: string[]
  }
  metrics: Metrics
  result: {
    elapsed_ms?: number
    checks?: Record<string, string>
    first_checks?: Record<string, string>
    patch?: { id?: string; ops?: string[]; diff?: string } | null
    review?: string
    summary?: string
    reason?: string
  }
  events: RecordingEvent[]
  lineage_complete: boolean
}
type Graph = { nodes: { id: string; kind: string; label: string }[]; edges: { source: string; target: string; relation: string }[] }
type CompareData = {
  left: Recording
  right: Recording
  comparable: boolean
  comparison_label: string
  mismatched_fields: { field: string; left: unknown; right: unknown }[]
}
type ReplayPreview = {
  eligible: boolean
  source_run_id: string
  policy: string
  exclude_checkpoint_id: string | null
  original_included_ids: string[]
  allowed_interventions: string[]
  manifest_digest: string | null
  mismatched_fields: { field: string }[]
  probable_request_count: number
  remaining_budget_micro_usd: number | null
  sentry_configured: boolean
  errors: string[]
  warnings: string[]
}

const short = (s?: string | null) => (s ? s.slice(0, 8) : '—')
const policyLabel = (s: string) =>
  ({ exclude_one: 'Exclude M1', baseline: 'Baseline', validated: 'Git validated', team_aware: 'Team-aware', author: 'Author prep' }[s] ?? s)
const scenarioLabel = (s?: string) =>
  ({ stale: 'Auth migration (B)', fresh: 'Original contract (A)', readme: 'README control (C)' }[s ?? ''] ?? s ?? '—')
const num = (v?: number | null) => (v == null ? '—' : v.toLocaleString())
const sec = (ms?: number | null) => (ms == null ? '—' : `${(ms / 1000).toFixed(2)} s`)
const usd = (u?: number | null) => (u == null ? '—' : `$${(u / 1e6).toFixed(6)}`)

async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetch('/api/' + path, init)
  const data = await r.json()
  if (!r.ok) throw Error(data.error || r.statusText)
  return data
}

function Checks({ values = {} }: { values?: Record<string, string> }) {
  return (
    <ul className="checks">
      {Object.entries(values).map(([k, v]) => (
        <li key={k}>
          <i className={v}>{v === 'passed' ? '✓' : v === 'skipped' ? '–' : '×'}</i>
          <span>{k.replace('test_session[', '').replace(']', '').replace(/^test_/, '').replaceAll('_', ' ')}</span>
          <small>{v}</small>
        </li>
      ))}
    </ul>
  )
}

function TimingBar({ rec }: { rec: Recording }) {
  const wall = rec.metrics.elapsed_ms
  if (wall == null || rec.series !== 'timing_v3') {
    return <p>Wall time {sec(wall)} · Separate timing measurements are available for timing_v3 recordings.</p>
  }
  const http = rec.metrics.http_ms ?? 0
  const reactive = rec.metrics.retry_wait_ms ?? 0
  const proactive = rec.metrics.proactive_wait_ms ?? 0
  const remainder = wall - http - reactive - proactive
  const other = remainder
  const overrun = -remainder
  const pct = (v: number) => wall > 0 ? `${(v / wall * 100).toFixed(1)}%` : '0%'
  const pieces = [
    { key: 'http', label: 'Successful HTTP attempts', value: http, cls: 'seg-http' },
    { key: 'reactive', label: 'Reactive retry waits', value: reactive, cls: 'seg-reactive' },
    { key: 'proactive', label: 'Proactive rate-limit waits', value: proactive, cls: 'seg-proactive' },
    { key: 'other', label: 'Other elapsed time', value: other, cls: 'seg-other' },
  ]
  return (
    <div className="timing-wrap">
      <h2>Where Did the Time Go?</h2>
      {overrun > 0 ? (
        <p className="notice timing-warning">
          Measured HTTP and wait intervals exceed wall time by {sec(overrun)}. Breakdown withheld because intervals overlap.
        </p>
      ) : (
        <>
          <div className="timing-bar" role="img" aria-label={`Non-overlapping timing breakdown of ${sec(wall)} wall time`}>
            {pieces.map((piece) => <span key={piece.key} className={piece.cls} style={{ width: pct(piece.value) }}
              title={`${piece.label}: ${sec(piece.value)}`} />)}
          </div>
          <div className="timing-legend">
            {pieces.map((piece) => <span key={piece.key}><b className={`dot-${piece.key}`} /> {piece.label} {sec(piece.value)}</span>)}
          </div>
        </>
      )}
      <p className="timing-total">Wall {sec(wall)} <span>·</span> Active elapsed {sec(rec.metrics.active_ms)}
        <small>Active elapsed includes HTTP time. Retry and proactive waits are excluded.</small>
      </p>
    </div>
  )
}

function TimingComparison({ runs }: { runs: ShortRun[] }) {
  const [records, setRecords] = useState<Recording[]>([])
  const [problem, setProblem] = useState('')
  useEffect(() => {
    let active = true
    const selected = runs.filter(r => r.series === 'timing_v3' && r.scenario === 'stale' && r.mode === 'live')
    const order = ['baseline', 'exclude_one', 'validated', 'team_aware']
    selected.sort((a,b) => order.indexOf(a.policy) - order.indexOf(b.policy))
    Promise.all(selected.map(r => api<Recording>('runs/' + r.id + '/recording')))
      .then(rows => { if (active) setRecords(rows) })
      .catch(e => { if (active) setProblem(String(e)) })
    return () => { active = false }
  }, [runs])
  if (problem) return <p role="alert">{problem}</p>
  if (!records.length) return null
  return <section className="series-table"><h2>Four policies · timing_v3</h2>
    <table><caption>Stale scenario. Each row is a recorded trial. Times in seconds.</caption>
    <thead><tr>{['Policy','Wall','HTTP¹','Reactive','Proactive','Active','Calls','Reads','Tokens in / out','USD'].map(x => <th key={x}>{x}</th>)}</tr></thead>
    <tbody>{records.map(r => <tr key={r.id}><th scope="row" title={r.id}>{policyLabel(r.policy)}</th>
      {[r.metrics.elapsed_ms,r.metrics.http_ms,r.metrics.retry_wait_ms,r.metrics.proactive_wait_ms,r.metrics.active_ms].map((v,i) => <td key={i}>{v == null ? '—' : (v/1000).toFixed(3)}</td>)}
      <td>{r.metrics.model_calls}</td><td>{r.metrics.file_reads}</td><td>{num(r.metrics.input_tokens)} / {num(r.metrics.output_tokens)}</td><td>{usd(r.metrics.micro_usd)}</td></tr>)}</tbody></table>
    <small>¹ Recorded duration of successful attempts. Time spent receiving a 429 response falls under other elapsed time.</small>
  </section>
}

function DiffView({ diff, onSelectLine }: { diff?: string; onSelectLine?: (line: string) => void }) {
  if (!diff) return <pre>No accepted patch</pre>
  return (
    <pre className="diff-view">
      {diff.split('\n').map((line, i) => {
        const isChange = (line.startsWith('+') && !line.startsWith('+++')) || (line.startsWith('-') && !line.startsWith('---'))
        const cls = line.startsWith('+') && !line.startsWith('+++')
          ? 'diff-line diff-add'
          : line.startsWith('-') && !line.startsWith('---')
            ? 'diff-line diff-del'
            : line.startsWith('@@')
              ? 'diff-line diff-hunk'
              : 'diff-line'
        return (
          <button
            type="button"
            key={i}
            className={cls}
            onClick={() => isChange && onSelectLine?.(line)}
            title={isChange ? 'Click to highlight linked trace event' : undefined}
          >
            {line || ' '}
          </button>
        )
      })}
    </pre>
  )
}

function MemoryLifecycle({ rec }: { rec: Recording }) {
  const m1 = rec.provenance?.find((p) => p.id === 'M1')
  const inv = m1?.invalidating_commits?.[0]
  const stepDecision = !m1
    ? 'unknown'
    : m1.included
      ? 'Included verbatim'
      : rec.included_ids.includes('M1:delta')
        ? 'Replaced with delta'
        : `Rejected (${m1.status})`
  const patchOps = rec.result.patch?.ops?.join(' → ') || 'No patch'
  const stages = [
    { k: '1. Created', v: m1 ? `Commit ${short(m1.source_commit)}` : 'Unknown', s: 'Author checkpoint', cls: 'ok' },
    { k: '2. Modified', v: inv ? `Commit ${short(inv.commit)}` : (rec.manifest.scenario === 'stale' ? 'Contract changed' : 'Unchanged'), s: inv ? inv.subject : 'No tracked change', cls: inv ? 'warn' : 'ok' },
    { k: '3. Detection', v: m1 ? m1.status : 'unknown', s: m1 ? m1.reason : '—', cls: m1?.status === 'changed' ? 'warn' : 'ok' },
    { k: '4. Policy', v: stepDecision, s: policyLabel(rec.policy), cls: m1?.included ? 'bad' : 'ok' },
    { k: '5. Agent Patch', v: patchOps, s: `${rec.metrics.file_reads} reads · ${rec.metrics.model_calls} calls`, cls: 'ok' },
    { k: '6. Verdict', v: rec.outcome ? rec.outcome.toUpperCase() : rec.status, s: rec.metrics.m1_exposed ? 'M1 exposed' : 'M1 withheld', cls: rec.outcome === 'pass' ? 'ok' : rec.outcome === 'fail' ? 'bad' : 'warn' },
  ]
  return (
    <div className="lifecycle" aria-label="Memory lifecycle">
      {stages.map((st) => (
        <div className={'life-step ' + st.cls} key={st.k}>
          <small>{st.k}</small>
          <b>{st.v}</b>
          <span>{st.s}</span>
        </div>
      ))}
    </div>
  )
}

function BenchmarksView({ pagination = [], negControl }: { pagination?: PaginationTrial[]; negControl?: NegativeControl }) {
  const policies = ['baseline', 'exclude_one', 'validated', 'team_aware']
  const summary = policies.map((pol) => {
    const rows = pagination.filter((r) => r.policy === pol)
    const complete = rows.filter((r) => r.status === 'complete')
    const passed = complete.filter((r) => r.checks?.all_passed === true)
    const totalCost = rows.reduce((a, r) => a + (r.settled_micro_usd || 0), 0)
    const avg = (fn: (r: PaginationTrial) => number) =>
      complete.length ? complete.reduce((a, r) => a + fn(r), 0) / complete.length : null
    return {
      policy: pol,
      n: rows.length,
      complete: complete.length,
      passed: passed.length,
      incorrect: rows.reduce((a, r) => a + (r.incorrect_patches || 0), 0),
      exposed: complete.filter((r) => r.m1_api_exposed).length,
      readServer: complete.filter((r) => r.read_server).length,
      costPerSuccess: passed.length ? totalCost / passed.length : null,
      inTok: avg((r) => r.input_tokens),
      outTok: avg((r) => r.output_tokens),
      reads: avg((r) => r.file_reads),
      activeMs: avg((r) => r.active_ms),
      backoffMs: avg((r) => r.backoff_ms),
    }
  })

  return (
    <section>
      <div className="eyebrow">Correctness vs Cost <span>/</span> relay-api pagination_v1 &amp; negative control C</div>
      <h1>Offset → cursor API migration benchmarks</h1>
      <p className="notice">
        <b>Root-cause &amp; Reviewer note:</b> In <code>relay-api</code> commit B (by Maya Patel), the repeated-cursor termination rule sits in both <code>api/spec.py</code> and <code>api/server.py</code>. <code>pagination_v1</code> executes the implementer role only (no reviewer role) to isolate memory policy effect without extra reviewer variance.
      </p>
      {pagination.length === 0 ? (
        <p className="muted">No pagination trials loaded yet. Open from the static snapshot or regenerate <code>snapshot.json</code>.</p>
      ) : (
        <div className="bench-table-wrap">
          <table className="bench-table">
            <thead>
              <tr>
                <th>Policy</th>
                <th>Pass rate</th>
                <th>Cost / pass</th>
                <th>In / Out tok (avg)</th>
                <th>Reads (avg)</th>
                <th>Read server.py</th>
                <th>Active / Retry ms</th>
                <th>Bad patches</th>
                <th>M1 exposed</th>
              </tr>
            </thead>
            <tbody>
              {summary.map((s) => {
                const rate = s.complete ? Math.round((s.passed / s.complete) * 100) : 0
                return (
                  <tr key={s.policy}>
                    <td><b>{policyLabel(s.policy)}</b></td>
                    <td>
                      <span className={'mini-bar ' + (rate === 100 ? '' : rate > 0 ? 'warn' : 'bad')} style={{ width: Math.max(8, rate * 0.6) }} />
                      {s.passed}/{s.complete} ({rate}%)
                    </td>
                    <td>{s.costPerSuccess == null ? 'undefined' : `${Math.round(s.costPerSuccess)} µUSD`}</td>
                    <td>{s.inTok == null ? '—' : `${Math.round(s.inTok)} / ${Math.round(s.outTok || 0)}`}</td>
                    <td>{s.reads == null ? '—' : s.reads.toFixed(1)}</td>
                    <td>{s.readServer}/{s.complete}</td>
                    <td>{s.activeMs == null ? '—' : `${Math.round(s.activeMs)} / ${Math.round(s.backoffMs || 0)}`}</td>
                    <td className={s.incorrect > 0 ? 'bad' : 'good'}>{s.incorrect}</td>
                    <td>{s.exposed}/{s.complete}</td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
      <h2>Negative Control — Commit C (README-only edit)</h2>
      {negControl ? (
        <div className="pairs">
          {Object.entries(negControl).map(([pol, item]) => (
            <article key={pol}>
              <div className="card-head">
                <h3>{policyLabel(pol)}</h3>
                <span className={item.included_ids.includes('M1_api') ? 'good' : 'bad'}>
                  {item.included_ids.includes('M1_api') ? '✓ M1_api retained' : '× Dropped'}
                </span>
              </div>
              <code>Commit C · {short(item.target_commit)}</code>
              <p>{item.decisions[0]?.reason || 'Tracked files unchanged'}</p>
            </article>
          ))}
        </div>
      ) : (
        <p className="muted">Negative control C data not present in snapshot.</p>
      )}
      <h2>Raw pagination_v1 observations ({pagination.length})</h2>
      <div className="bench-table-wrap">
        <table className="bench-table">
          <thead>
            <tr><th>Run</th><th>Policy</th><th>Trace</th><th>Read path order</th><th>Patch</th><th>Verdict</th><th>µUSD</th></tr>
          </thead>
          <tbody>
            {pagination.map((r) => (
              <tr key={r.run_id}>
                <td><code>{r.run_id.slice(0, 14)}</code></td>
                <td>{policyLabel(r.policy)}</td>
                <td><code>{r.trace_id ? r.trace_id.slice(0, 12) : 'n/a'}</code></td>
                <td><small>{(r.read_paths || []).join(' → ') || `${r.file_reads} reads`}</small></td>
                <td><code>{r.patches.join(', ') || 'none'}</code></td>
                <td className={r.checks?.all_passed ? 'good' : 'bad'}>{r.checks?.all_passed ? 'pass 4/4' : 'fail'}</td>
                <td>{r.settled_micro_usd}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  )
}

function ProvenancePanel({ items }: { items?: ProvenanceItem[] }) {
  if (!items || !items.length) return <p className="muted">No provenance recorded.</p>
  return (
    <div className="prov-list">
      {items.map((p) => (
        <div className={'prov-card ' + (p.included ? 'prov-ok' : 'prov-stale')} key={p.id}>
          <div className="prov-head">
            <b>{p.id}</b>
            <span className={p.included ? 'good' : 'bad'}>{p.status} · {p.included ? 'included' : 'withheld'}</span>
          </div>
          <div className="prov-chain">
            <span>Author: <code>{p.author}</code></span>
            <span>→</span>
            <code>{short(p.source_commit)}</code>
            <span>→</span>
            <code>{short(p.target_commit)}</code>
          </div>
          <small>{p.reason}</small>
          {p.invalidating_commits.map((c) => (
            <div className="prov-inv" key={c.commit}>
              <b>Invalidated by <code>{short(c.commit)}</code></b> — {c.subject} <small>({c.author})</small>
              <div>{c.files.map((f) => <code key={f.path} className="file-chip">{f.status} {f.path}</code>)}</div>
            </div>
          ))}
        </div>
      ))}
    </div>
  )
}

function App() {
  const [runs, setRuns] = useState<ShortRun[]>([])
  const [snapshot, setSnapshot] = useState<SnapshotBundle | null>(null)
  const [benchPagination, setBenchPagination] = useState<PaginationTrial[]>([])
  const [benchNeg, setBenchNeg] = useState<NegativeControl | undefined>()
  const [hideExploratory, setHideExploratory] = useState(true)
  const [id, select] = useState('')
  const [rec, setRec] = useState<Recording>()
  const [graph, setGraph] = useState<Graph>()
  const [tab, setTab] = useState<'Investigation' | 'Compare' | 'Benchmarks'>('Investigation')
  const [linkedSeq, setLinkedSeq] = useState<number | null>(null)
  const [node, setNode] = useState('M1')
  const [leftId, setLeftId] = useState('')
  const [rightId, setRightId] = useState('')
  const [cmp, setCmp] = useState<CompareData>()
  const [step, setStep] = useState(0)
  const [playing, setPlaying] = useState(false)
  const [speed, setSpeed] = useState(1)
  const [skipWaits, setSkipWaits] = useState(false)
  const [err, error] = useState('')
  const [notice, setNotice] = useState('')
  const [preview, setPreview] = useState<ReplayPreview | null>(null)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    let active = true
    const load = async () => {
      try {
        let rows: ShortRun[]
        try {
          rows = await api<ShortRun[]>('runs')
          fetch('/snapshot.json')
            .then((r) => (r.ok ? r.json() : null))
            .then((s: SnapshotBundle | null) => {
              if (active && s) {
                setBenchPagination(s.pagination || [])
                setBenchNeg(s.negative_control_C)
              }
            })
            .catch(() => {})
        } catch {
          const snapRes = await fetch('/snapshot.json')
          if (!snapRes.ok) throw Error('Backend unavailable and no snapshot.json found')
          const snap = (await snapRes.json()) as SnapshotBundle
          if (!active) return
          setSnapshot(snap)
          setBenchPagination(snap.pagination || [])
          setBenchNeg(snap.negative_control_C)
          rows = snap.runs
        }
        if (!active) return
        setRuns(rows)
        const defVal =
          rows.find((r) => r.series === 'timing_v3' && r.policy === 'exclude_one' && r.outcome === 'pass') ||
          rows.find((r) => r.policy === 'validated' && r.outcome === 'pass') ||
          rows[0]
        const defBase =
          rows.find((r) => r.series === 'timing_v3' && r.policy === 'baseline' && r.outcome === 'pass') ||
          rows.find((r) => r.policy === 'baseline' && r.outcome === 'pass')
        select((v) => v || defVal?.id || '')
        setLeftId((v) => v || defBase?.id || defVal?.id || '')
        setRightId((v) => v || defVal?.id || '')
      } catch (e) {
        if (active) error(String(e))
      }
    }
    void load()
    return () => {
      active = false
    }
  }, [])

  useEffect(() => {
    if (!id) return
    let active = true
    setPlaying(false)
    const load = async () => {
      try {
        if (snapshot) {
          const r = snapshot.recordings[id]
          const g = snapshot.lineages[id] || { nodes: [], edges: [] }
          if (r && active) {
            setRec(r)
            setGraph(g)
            setStep(r.events.length ? r.events.length - 1 : 0)
          }
          return
        }
        const [r, g] = await Promise.all([
          api<Recording>('runs/' + id + '/recording'),
          api<Graph>('runs/' + id + '/lineage'),
        ])
        if (!active) return
        setRec(r)
        setGraph(g)
        setStep(r.events.length ? r.events.length - 1 : 0)
      } catch (e) {
        if (active) error(String(e))
      }
    }
    void load()
    return () => {
      active = false
    }
  }, [id, snapshot])

  useEffect(() => {
    if (tab !== 'Compare' || !leftId || !rightId) return
    let active = true
    if (snapshot) {
      const left = snapshot.recordings[leftId]
      const right = snapshot.recordings[rightId]
      if (left && right && active) {
        const mismatches: { field: string; left: unknown; right: unknown }[] = []
        for (const f of ['series_id', 'target_commit', 'model_id', 'implementation_digest'] as const) {
          if (left.manifest[f] !== right.manifest[f]) mismatches.push({ field: f, left: left.manifest[f], right: right.manifest[f] })
        }
        setCmp({
          left, right, comparable: mismatches.length === 0,
          comparison_label: mismatches.length === 0 ? 'Matched series & inputs' : 'Cross-version or mismatched inputs',
          mismatched_fields: mismatches,
        })
      }
      return
    }
    api<CompareData>(`compare?left=${encodeURIComponent(leftId)}&right=${encodeURIComponent(rightId)}`)
      .then((d) => {
        if (active) setCmp(d)
      })
      .catch((e) => {
        if (active) error(String(e))
      })
    return () => {
      active = false
    }
  }, [tab, leftId, rightId, snapshot])

  useEffect(() => {
    if (!playing || !rec || !rec.events.length) return
    const cur = rec.events[step]
    const isWait = cur?.kind === 'rate_limit' || cur?.kind === 'rate_limit_wait'
    const delay = isWait && skipWaits ? 150 : Math.max(200, Math.round(900 / speed))
    const timer = setTimeout(() => {
      setStep((s) => {
        if (s + 1 >= rec.events.length) {
          setPlaying(false)
          return s
        }
        return s + 1
      })
    }, delay)
    return () => clearTimeout(timer)
  }, [playing, step, speed, skipWaits, rec])

  const visibleRuns = useMemo(
    () => (hideExploratory ? runs.filter((r) => r.series !== 'exploratory') : runs),
    [runs, hideExploratory],
  )

  async function copySummary() {
    if (!rec) return
    try {
      const r = await fetch(`/api/runs/${rec.id}/export?format=md`)
      if (!r.ok) throw Error('Export failed')
      const text = await r.text()
      await navigator.clipboard.writeText(text)
      setNotice('Sanitized summary copied to clipboard.')
      setTimeout(() => setNotice(''), 3000)
    } catch (e) {
      error(String(e))
    }
  }

  async function openPreflight() {
    if (!rec) return
    setBusy(true)
    try {
      const p = await api<ReplayPreview>(`runs/${rec.id}/replay/preview`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ policy: 'exclude_one', exclude_checkpoint_id: 'M1' }),
      })
      setPreview(p)
      error('')
    } catch (e) {
      error(String(e))
    } finally {
      setBusy(false)
    }
  }

  async function confirmReplay() {
    if (!preview || !preview.eligible) return
    setBusy(true)
    try {
      const res = await api<{ id: string }>(`runs/${preview.source_run_id}/replay`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          policy: preview.policy,
          exclude_checkpoint_id: preview.exclude_checkpoint_id,
          expected_manifest_digest: preview.manifest_digest,
          idempotency_key: crypto.randomUUID(),
          live: true,
        }),
      })
      setPreview(null)
      select(res.id)
      const rows = await api<ShortRun[]>('runs')
      setRuns(rows)
    } catch (e) {
      error(String(e))
    } finally {
      setBusy(false)
    }
  }

  const m = rec?.manifest
  const note = m?.notes.find((n) => n.id === node)
  const decisions = rec?.phases.handoff_decisions || []
  const selected = decisions.find((d) => d.checkpoint === node)
  const exposure = (rec?.events || []).filter((e) => e.kind === 'request' && e.data.included?.includes(node))
  const visibleEvents = (rec?.events || []).slice(0, step + 1)
  const descend = new Set([node])
  for (const edge of graph?.edges || []) {
    if (descend.has(edge.source)) descend.add(edge.target)
  }

  return (
    <>
      <header>
        <strong className="logo"><span>◈</span> RELAY</strong>
        <span className="repo">relay-shop</span>
        <nav>
          {(['Investigation', 'Compare', 'Benchmarks'] as const).map((t) => (
            <button className={tab === t ? 'active' : ''} onClick={() => setTab(t)} key={t}>
              {t}
            </button>
          ))}
        </nav>
        <span className="badge-recorded">{snapshot ? 'Public read-only snapshot · Offline' : 'Recorded run · Local workspace'}</span>
      </header>
      <div className="walkthrough">
        <span><b>1. Lifecycle</b> — Track M1 from commit A → B invalidation</span>
        <span><b>2. Patch Trace</b> — Click any +/- line to highlight its recorded tool event</span>
        <span><b>3. Benchmarks</b> — Compare Correctness vs Cost &amp; commit C control</span>
      </div>
      {err && (
        <div role="alert" className="error">
          {err} <button onClick={() => error('')}>Dismiss</button>
        </div>
      )}
      {notice && <div className="notice-bar">{notice}</div>}
      <div className="shell">
        <aside>
          <section className="aside-title">
            <h2>Runs ({visibleRuns.length})</h2>
          </section>
          <label className="filter-toggle">
            <input type="checkbox" checked={hideExploratory} onChange={(e) => setHideExploratory(e.target.checked)} />
            Hide exploratory
          </label>
          {visibleRuns.map((r) => (
            <button
              className={'run ' + (r.id === id ? 'sel' : '')}
              key={r.id}
              onClick={() => {
                select(r.id)
                setNode('M1')
              }}
            >
              <b>{policyLabel(r.policy)}</b>
              <span className={r.outcome === 'pass' ? 'good' : r.outcome === 'fail' ? 'bad' : 'muted'}>
                {r.outcome || r.status}
              </span>
              <code>{r.id.slice(0, 12)}</code>
              <small>{r.series || r.mode}</small>
            </button>
          ))}
        </aside>
        <main>
          {tab === 'Benchmarks' ? (
            <BenchmarksView pagination={benchPagination} negControl={benchNeg} />
          ) : !rec || !m ? (
            <section>
              <h1>Recorded Investigation</h1>
              <p>{id ? 'Loading saved recording…' : 'No recorded runs found.'}</p>
            </section>
          ) : tab === 'Compare' ? (
            <section>
              <div className="eyebrow">Recorded comparison <span>/</span> Offline · Zero provider cost</div>
              <h1>Side-by-side policy &amp; trace comparison</h1>
              <TimingComparison runs={runs} />
              <div className="compare-controls">
                <label>
                  Left{' '}
                  <select value={leftId} onChange={(e) => setLeftId(e.target.value)}>
                    {runs.map((r) => (
                      <option key={r.id} value={r.id}>
                        {r.id.slice(0, 12)} · {policyLabel(r.policy)} · {r.series} ({r.outcome || r.status})
                      </option>
                    ))}
                  </select>
                </label>
                <label>
                  Right{' '}
                  <select value={rightId} onChange={(e) => setRightId(e.target.value)}>
                    {runs.map((r) => (
                      <option key={r.id} value={r.id}>
                        {r.id.slice(0, 12)} · {policyLabel(r.policy)} · {r.series} ({r.outcome || r.status})
                      </option>
                    ))}
                  </select>
                </label>
              </div>
              {cmp && (
                <>
                  <p className="notice">
                    <strong>{cmp.comparison_label}</strong>
                    {cmp.mismatched_fields.length > 0 &&
                      ` — differs in: ${cmp.mismatched_fields.map((x) => x.field).join(', ')}`}
                  </p>
                  <div className="pairs">
                    {[cmp.left, cmp.right].map((side) => (
                      <article key={side.id}>
                        <div className="card-head">
                          <h3>{policyLabel(side.policy)}</h3>
                          <span className={side.outcome === 'pass' ? 'good' : side.outcome === 'fail' ? 'bad' : 'muted'}>
                            {side.outcome || side.status}
                          </span>
                        </div>
                        <code>
                          {side.id.slice(0, 12)} · {side.series} · trace {side.trace_id ? side.trace_id.slice(0, 12) : 'n/a'}
                        </code>
                        <div className="kv-grid">
                          <span>M1 exposed</span><b>{side.metrics.m1_exposed ? 'Yes' : 'No'}</b>
                          <span>Calls / reads</span><b>{side.metrics.model_calls} / {side.metrics.file_reads}</b>
                          <span>Retries / waits</span><b>{side.metrics.retries} / {sec(side.metrics.backoff_ms)}</b>
                          <span>Tokens (in/out)</span><b>{num(side.metrics.input_tokens)} / {num(side.metrics.output_tokens)}</b>
                          <span>Settled cost</span><b>{usd(side.metrics.settled_micro_usd)}</b>
                          <span>Wall / active</span><b>{sec(side.metrics.elapsed_ms)} / {sec(side.metrics.active_ms)}</b>
                        </div>
                        <TimingBar rec={side} />
                        <h4>Protected checks</h4>
                        <Checks values={side.result.checks} />
                        <h4>Patch diff</h4>
                        <DiffView diff={side.result.patch?.diff} />
                      </article>
                    ))}
                  </div>
                </>
              )}
            </section>
          ) : (
            <>
              <div className="eyebrow">
                Recorded run · {rec.series} <span>/</span> {scenarioLabel(m.scenario)}
              </div>
              <h1>{policyLabel(rec.policy)} · {scenarioLabel(m.scenario)}</h1>
              <div className="meta">
                <code>{short(m.target_commit)}</code>
                <span>{policyLabel(rec.policy)}</span>
                <span className={rec.outcome === 'pass' ? 'good' : rec.outcome === 'fail' ? 'bad' : 'muted'}>
                  {rec.outcome === 'pass' ? '✓ Checks passed' : rec.outcome === 'fail' ? '× Checks failed' : rec.status}
                </span>
                <span>M1: <b>{rec.metrics.m1_exposed ? 'Included' : 'Withheld'}</b></span>
                <span>Trace: <code>{rec.trace_id ? rec.trace_id.slice(0, 12) : 'unavailable'}</code></span>
              </div>
              <MemoryLifecycle rec={rec} />
              <TimingBar rec={rec} />
              <div className="playback">
                <button onClick={() => {
                  if (!playing && step === rec.events.length - 1) setStep(0)
                  setPlaying((p) => !p)
                }}>{playing ? 'Pause' : 'Play'}</button>
                <button onClick={() => setStep((s) => Math.max(0, s - 1))}>Prev</button>
                <button onClick={() => setStep((s) => Math.min((rec.events.length || 1) - 1, s + 1))}>Next</button>
                <select value={speed} onChange={(e) => setSpeed(Number(e.target.value))}>
                  {[1, 2, 4].map((v) => (
                    <option key={v} value={v}>{v}×</option>
                  ))}
                </select>
                <label className="skip-toggle">
                  <input type="checkbox" checked={skipWaits} onChange={(e) => setSkipWaits(e.target.checked)} />
                  Skip waits
                </label>
                <input
                  type="range"
                  min={0}
                  max={Math.max(0, rec.events.length - 1)}
                  value={step}
                  onChange={(e) => {
                    setPlaying(false)
                    setStep(Number(e.target.value))
                  }}
                />
                <code>{visibleEvents.length}/{rec.events.length}</code>
              </div>
              <div className="columns">
                <div>
                  <h2>Evidence lineage</h2>
                  {!rec.lineage_complete && <p className="notice">Historical lineage incomplete — missing links marked Unknown.</p>}
                  <div className="graph">
                    {graph?.nodes.map((n, i) => (
                      <button
                        key={n.id}
                        className={(n.id === node ? 'chosen ' : '') + (descend.has(n.id) ? 'related' : '')}
                        onClick={() => setNode(n.id)}
                      >
                        <svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true">
                          <path d={n.kind === 'checkpoint' ? 'M12 2L22 12L12 22L2 12Z' : 'M4 4H20V20H4Z'} fill="none" stroke="currentColor" strokeWidth="1.6" />
                          <circle cx="12" cy="12" r="2" fill="currentColor" />
                        </svg>
                        <span>
                          <small>{n.kind}</small>
                          {n.label}
                        </span>
                        <code>{String(i + 1).padStart(2, '0')}</code>
                      </button>
                    ))}
                  </div>
                  <h2>Event timeline</h2>
                  {visibleEvents.map((e) => (
                    <div className={'event ' + (linkedSeq === e.sequence ? 'linked' : '')} key={e.sequence}>
                      <code>{String(e.sequence).padStart(2, '0')}</code>
                      <b>{e.kind}</b>
                      <small>
                        {e.data.path ||
                          e.data.name ||
                          e.data.role ||
                          (e.data.actual_wait_ms != null ? `${e.data.actual_wait_ms} ms` : '') ||
                          (e.data.wait_ms != null ? `${e.data.wait_ms} ms` : '') ||
                          new Date(e.time).toLocaleTimeString()}
                      </small>
                    </div>
                  ))}
                </div>
                <div className="inspector">
                  <h2>{note ? 'Checkpoint inspector' : 'Evidence inspector'}</h2>
                  {note ? (
                    <>
                      <label>{note.id} · {note.author_role}</label>
                      <blockquote>{note.summary}</blockquote>
                      <code>{short(note.source_commit)} → {short(m.target_commit)}</code>
                      <p>{selected ? `${selected.decision} · ${selected.reason}` : 'Unknown decision'}</p>
                      {note.dependencies.map((d) => (
                        <div className="dep" key={d.path}>
                          <code>{d.path}</code>
                          <small>{d.sha256.slice(0, 12)}</small>
                        </div>
                      ))}
                      <p>{exposure.length} model requests received {node}</p>
                    </>
                  ) : (
                    <code>{node}</code>
                  )}
                  <h2>Memory provenance</h2>
                  <ProvenancePanel items={rec.provenance} />
                  <h2>Sentry Conversations</h2>
                  <div className="conv-list">
                    {(rec.conversations || []).map((c) => (
                      <div className="dep" key={c.conversation_id}>
                        <b>{c.role}</b>
                        <code>{c.conversation_id}</code>
                      </div>
                    ))}
                  </div>
                  <h2>Protected checks</h2>
                  <Checks values={rec.result.checks} />
                  <details open>
                    <summary>Logout patch (click a changed line to jump to its trace event)</summary>
                    <DiffView
                      diff={rec.result.patch?.diff}
                      onSelectLine={(line) => {
                        const targetEvent =
                          rec.events.find((e) => e.kind === 'patch') ||
                          rec.events.find((e) => e.kind === 'source' && line.includes('store') && e.data.path?.includes('store'))
                        if (targetEvent) {
                          setLinkedSeq(targetEvent.sequence)
                          setStep((s) => Math.max(s, rec.events.findIndex((x) => x.sequence === targetEvent.sequence)))
                          setNotice(`Linked line to event #${targetEvent.sequence} (${targetEvent.kind}).`)
                          setTimeout(() => setNotice(''), 3000)
                        }
                      }}
                    />
                  </details>
                  <div className="actions">
                    <button onClick={copySummary} disabled={!!snapshot}>Copy sanitized summary</button>
                    <button
                      onClick={openPreflight}
                      disabled={!!snapshot || busy || m.mode !== 'live' || !['failed', 'complete', 'timed_out'].includes(rec.status)}
                    >
                      Replay without M1 (preflight)
                    </button>
                  </div>
                </div>
              </div>
              <footer>
                <span>Model calls <b>{rec.metrics.model_calls}</b></span>
                <span>Reads <b>{rec.metrics.file_reads}</b></span>
                <span>Input / output <b>{num(rec.metrics.input_tokens)} / {num(rec.metrics.output_tokens)}</b></span>
                <span>Cost <b>{usd(rec.metrics.settled_micro_usd)}</b></span>
                <span>Wall / active <b>{sec(rec.metrics.elapsed_ms)} / {sec(rec.metrics.active_ms)}</b></span>
              </footer>
            </>
          )}
        </main>
      </div>
      {preview && (
        <div className="overlay">
          <section role="dialog" aria-modal="true" aria-label="Replay preflight">
            <h2>Replay preflight (read-only)</h2>
            <p>Source: <code>{preview.source_run_id}</code></p>
            <p>Original included: <code>{preview.original_included_ids.join(', ') || 'none'}</code></p>
            <p>Probable max model calls: <b>{preview.probable_request_count}</b></p>
            <p>Remaining budget: <b>{usd(preview.remaining_budget_micro_usd)}</b></p>
            <p>Sentry configured: <b>{preview.sentry_configured ? 'Yes' : 'No'}</b></p>
            {preview.errors.map((e, i) => <p key={i} className="bad">{e}</p>)}
            {preview.warnings.map((w, i) => <p key={i} className="notice">{w}</p>)}
            <div className="actions">
              <button disabled={busy || !preview.eligible} onClick={confirmReplay}>
                Confirm live rerun (may spend credits)
              </button>
              <button autoFocus onClick={() => setPreview(null)}>Close</button>
            </div>
          </section>
        </div>
      )}
    </>
  )
}

createRoot(document.getElementById('root')!).render(<App />)
