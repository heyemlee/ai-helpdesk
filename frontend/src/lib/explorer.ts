import type { SqlStep, StreamProgressEvent, TurnEvent } from '@/api/types'
import type { Lang } from '@/i18n'
import { existsText } from '@/lib/sql/format'
import { fallbackAgent, type ChatMessage } from '@/hooks/useChatStream'

export type Section = 'Trace' | 'Sources' | 'SQL' | 'Retrieval' | 'Handoff' | 'Revisions'
export type Selection = { section: Section; source?: string }
export type Fields = Record<string, unknown>
export type Node = {
  id: string
  kind: string
  status: string
  fields: Fields
  section?: Section
  ms?: number
}

export const display = (v: unknown) => v == null ? '—' : typeof v === 'object' ? JSON.stringify(v) : String(v)
export const record = (v: unknown): Fields => v && typeof v === 'object' && !Array.isArray(v) ? v as Fields : {}

export function evidence(m: ChatMessage, lang: Lang = 'zh') {
  const data = m.result?.business_data ?? m.meta?.business_data
  const knowledge = m.result?.knowledge ?? m.meta?.knowledge
  const docs = m.result?.knowledge_sources ?? m.meta?.knowledge_sources ?? []
  // Use only the checked cells, never the raw query rows or unselected tool results.
  // Each lookup numbers its own steps, so shift the earlier ones behind the steps already listed.
  const steps: SqlStep[] = []
  const cells = [data, ...(data?.earlier_lookups ?? [])].flatMap(lookup => {
    const offset = steps.length
    steps.push(...(lookup?.evidence_payload?.steps ?? []))
    return (lookup?.evidence ?? []).filter(c => c && typeof c.field === 'string' && 'value' in c)
      .map((c): Fields => typeof c.step_index === 'number' ? { ...c, step_index: c.step_index + offset } : c)
  })
  const sources = [
    ...cells.map((c, i) => ({
      id: 'cell-' + i, label: String(c.field), value: existsText(c.value, c.unit, lang) ?? [display(c.value), c.unit].filter(Boolean).join(' '),
      cell: c, doc: undefined,
    })),
    ...docs.map((d, i) => ({
      id: 'doc-' + i, label: d.doc_title || d.title || d.doc_id || d.chunk_id,
      value: d.policy?.version || d.retrieval, doc: d, cell: undefined,
    })),
  ]
  return { sources, steps, data, knowledge, docs, caseId: m.result?.case_id || m.caseId }
}
export type Source = ReturnType<typeof evidence>['sources'][number]

export function sections(m: ChatMessage, nodes: Node[]): Section[] {
  const { data, knowledge, docs, caseId } = evidence(m)
  const tabs: Section[] = ['Trace', 'Sources']
  const has = (s: Section) => nodes.some(n => n.section === s)
  if (data?.attempted || data?.run_id || data?.evidence?.length || has('SQL')) tabs.push('SQL')
  if (knowledge?.attempted || docs.length || has('Retrieval')) tabs.push('Retrieval')
  if (m.result?.handoff || (!caseId && (m.result?.ticket_id || m.ticketId)) || has('Handoff')) tabs.push('Handoff')
  if (caseId || m.result?.handoff_review) tabs.push('Revisions')
  return tabs
}

function outcome(d: Fields) {
  const status = String(d.status || d.outcome || '')
  if (d.service_unavailable || d.unavailable_reason || d.case_rejection === 'service_unavailable') return 'unavailable'
  if (d.case_applied === false || d.skipped) return 'skipped'
  if (['unavailable', 'not_configured', 'unavailable_tool', 'blocked'].includes(status)) return 'unavailable'
  if (['skipped', 'not_applicable', 'refused', 'budget'].includes(status)) return 'skipped'
  if (d.is_error || d.success === false || ['error', 'failed', 'invalid_args', 'not_created'].includes(status)) return 'failed'
  if (d.degraded || d.llm_failed || ['degraded', 'paused'].includes(status)) return 'degraded'
  if (d.dedup || d.cached) return 'reused'
  if (['unverified', 'empty', 'running', 'retried', 'queued', 'pending'].includes(status)) return status
  return 'ok'
}

function destination(kind: string, fields: Fields): Section | undefined {
  if (kind === 'retrieval_stage' || fields.tool === 'knowledge_search' || ['rewrite','rerank'].includes(String(fields.purpose))) return 'Retrieval'
  if (fields.tool === 'order_data_query' || kind === 'sql') return 'SQL'
  if (['handoff', 'ticket_created'].includes(kind)) return 'Handoff'
}

function progressNode(p: StreamProgressEvent, i: number, live: boolean): Node {
  const kind = p.stage === 'helpdesk.retrieval' ? 'retrieval_stage'
    : p.stage.startsWith('helpdesk.') ? p.stage.slice(9) : 'sql'
  const fields = { ...p }
  const status = p.status && p.status !== 'running' || p.outcome ? outcome(fields)
    : p.stage === 'repair' ? 'retried' : live ? 'running' : 'observed'
  return { id: 'progress-' + i, kind, status, fields, section: destination(kind, fields), ms: p.latency_ms ?? undefined }
}

// Keep the server's sequence. Only use whitelisted inputs from the original-text
// portion. Model output, system prompts and raw tool responses are not diagnostics.
function recordedNodes(events: TurnEvent[]): Node[] {
  return [...events].sort((a, b) => a.seq - b.seq).map(e => {
    const d = e.data
    const trace = record(d.trace)
    const fields: Fields = { ...trace, ...d, agent: e.agent || d.agent_type, step: e.step ?? undefined,
      call_id: e.call_id, input: undefined, output: undefined }
    if (e.type === 'tool_started' || e.type === 'tool_call') fields.input = e.body?.args
    if (e.type === 'turn_started') {
      fields.input = e.body?.message
      fields.run_id = record(d.run).run_id
      fields.attempt = record(d.run).attempt
    }
    if (e.type === 'intent_voted') fields.entities = e.body?.entities
    if (e.type === 'prefetch_planned') fields.reason = d.skipped || record(d.not_queried).reason
    if (e.type === 'turn_completed') fields.output = e.body?.shown || e.body?.response
    if (e.type === 'handoff') fields.reason = d.reason || e.body?.reason
    if (e.type === 'guard_replaced') {
      const violations = e.body?.violations
      fields.reason = d.reason || (Array.isArray(violations)
        ? violations.map(v => record(v).reason).filter(Boolean) : undefined)
    }
    const status = e.type === 'turn_abandoned' && d.reason === 'superseded' ? 'retried'
      : ['turn_failed', 'turn_aborted', 'turn_abandoned'].includes(e.type) ? 'failed'
      : ['loop_fallback', 'agent_fallback'].includes(e.type) ? 'degraded'
      : e.type === 'guard_replaced' ? 'blocked'
      : e.type === 'preamble_discarded' ? 'skipped'
      : d.service_unavailable ? 'unavailable'
      : e.type.endsWith('_started') ? 'observed' : outcome(fields)
    return { id: 'event-' + e.seq, kind: e.type, status, fields, section: destination(e.type, fields),
      ms: typeof d.latency_ms === 'number' ? d.latency_ms : undefined }
  })
}

export const TERMINAL_EVENTS = ['turn_completed', 'turn_aborted', 'turn_failed', 'turn_abandoned']
/** The backend writes the log asynchronously: a log without a terminal event is still being written. */
export const logComplete = (events: TurnEvent[] = []) => events.some(e => TERMINAL_EVENTS.includes(e.type))

export function buildTrace(m: ChatMessage, events: TurnEvent[] = [], question?: string): Node[] {
  const nodes: Node[] = []
  const { meta, routing, result } = m
  const { data, knowledge, docs } = evidence(m)
  const run = result?.run ?? meta?.run
  const attempt = run?.attempt ?? m.attempt
  const degrade = result?.degrade ?? meta?.degrade ?? m.degrade
  const add = (kind: string, status: string, fields: Fields, section?: Section) => {
    nodes.push({ id: kind + '-' + nodes.length, kind, status, fields, section,
      ms: typeof fields.latency_ms === 'number' ? fields.latency_ms : undefined })
  }
  const has = (kind: string) => nodes.some(n => n.kind === kind)
  if (attempt && attempt > 1) add('worker', 'retried', { attempt, resumed_from: run?.resumed_from })
  if (degrade?.level) add('degrade', 'degraded', { ...degrade })
  const logged = recordedNodes(events)
  // Retain the position of background events following the terminal event.
  const end = logged.findIndex(n => TERMINAL_EVENTS.includes(n.kind))
  const terminal = end >= 0 ? logged.slice(end) : []
  if (logged.length) {
    nodes.push(...(end >= 0 ? logged.slice(0, end) : logged))
    // The SQL agent's live stages are not repeated in the helpdesk event log.
    const index = nodes.findIndex(n => n.kind === 'tool_call' && n.section === 'SQL')
    const sql = (m.progress ?? []).flatMap((p, i) => p.stage.startsWith('helpdesk.') ? [] : [progressNode(p, i, false)])
    nodes.splice(index < 0 ? nodes.length : index, 0, ...sql)
  } else {
    const progress = m.progress ?? []
    if (!m.restored && !m.error && !m.result && !m.meta && !progress.length) {
      add('turn_started', 'running', { input: question, run_id: m.runId })
    }
    progress.forEach((p, i) => {
      const live = !m.error && !result && (p.stage === 'helpdesk.retrieval' ? p.status === 'running'
        : p.stage === 'helpdesk.tool_call' ? !progress.some(x => x.stage === 'helpdesk.tool_result' && x.call_id === p.call_id)
        : !meta && (p.stage === 'helpdesk.gathering' || i === progress.length - 1))
      nodes.push(progressNode(p, i, live))
    })
  }
  if (meta?.intent && !has('intent_voted')) add('intent_voted', 'ok', {
    input: question, intent: meta.intent, strategy: meta.intent_strategy, confidence: meta.intent_confidence,
    latency_ms: meta.intent_latency_ms, entities: meta.entities,
  })
  if (knowledge?.attempted && !nodes.some(n => n.kind === 'tool_call' && n.fields.tool === 'knowledge_search')) {
    add('knowledge', knowledge.degraded ? 'degraded' : knowledge.evidence_ok === false ? 'unverified'
      : outcome({ status: knowledge.lookup_status }), { ...knowledge, passages: docs.length }, 'Retrieval')
  }
  if (knowledge?.corrected && !nodes.some(n => n.fields.round === 2)) add('correction', 'retried', { evidence_ok: knowledge.evidence_ok }, 'Retrieval')
  if (data?.outcome && !nodes.some(n => n.kind === 'tool_call' && n.fields.tool === 'order_data_query')) {
    add('sql', outcome({ ...data }), { outcome: data.outcome, databases: data.databases, reason: data.reason,
      reasons: data.reasons, execution_status: data.execution_status, run_id: data.run_id }, data.attempted || data.run_id ? 'SQL' : undefined)
  }
  if (routing && !has('routed') && !has('fact_proposed')) add('routed', 'ok', { ...routing })
  if (!logged.length) {
    for (const call of result?.trajectory ?? []) {
      if (call.actor === 'rule' && (call.tool === 'knowledge_search' ? knowledge?.attempted : data?.attempted)) continue
      if (call.call_id && nodes.some(n => n.fields.call_id === call.call_id && n.kind === 'tool_result')) continue
      add('tool_call', outcome({ ...call }), { ...call, input: call.args }, destination('tool_call', { ...call }))
    }
  }
  if (m.streaming && routing && !result && !m.error) add('agent_answered', 'running', { agent: routing.primary_agent })
  if (fallbackAgent(routing, result) && !has('agent_fallback')) add('agent_fallback', 'degraded', { agent: result?.agent_type })
  if (result?.answer_usage?.fallback && !has('loop_fallback')) add('loop_fallback', 'degraded', { reason: result.answer_usage.fallback })
  if (!has('guard_replaced')) for (const v of result?.policy_violations ?? []) add('guard_replaced', 'blocked', { rule: v.rule, reason: v.reason })
  if (result?.handoff && !has('handoff')) add('handoff', result.ticket_status === 'not_created' ? 'failed' : 'ok',
    { reason: result.handoff_reason, ticket_id: result.ticket_id, notification: result.ticket_notification }, 'Handoff')
  if (result?.handoff_review) add('review', 'observed', { ...result.handoff_review }, 'Revisions')
  if (terminal.length) {
    const completed = terminal[0]
    if (completed?.fields.case_applied === false && result?.case_rejection) {
      completed.fields.reason = result.case_rejection
      completed.status = outcome({ ...completed.fields, case_rejection: result.case_rejection })
    }
    nodes.push(...terminal)
  }
  else if (result && !m.error && (result.agent_type || result.response || result.service_unavailable || result.case_applied === false)) {
    add('turn_completed', outcome({ ...result }), { agent: result.agent_type, reason: result.case_rejection || result.unavailable_reason,
      case_applied: result.case_applied, case_version: result.case_version,
      answer_origin: result.answer_origin, answer_model_invoked: result.answer_model_invoked, latency_ms: result.latency_ms,
      usage: result.answer_usage, output: result.response })
  }
  if (m.reconnecting) add('connection', 'running', { run_id: m.runId })
  if (m.error && !has('turn_failed')) add('turn_failed', m.errorStatus === 503 ? 'unavailable' : 'failed', { reason: m.error, http: m.errorStatus })
  return nodes
}
