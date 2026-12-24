import { useEffect, useRef, useState, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api, ApiError, caseApi } from '@/api/client'
import { usePermissions } from '@/auth/session'
import { useTicket } from '@/api/hooks'
import { useSqlRun, useSqlRunEvents } from '@/api/sql/hooks'
import { useT } from '@/i18n'
import { buildTrace, display, evidence, logComplete, sections, type Fields, type Node, type Section, type Selection, type Source } from '@/lib/explorer'
import { existsText } from '@/lib/sql/format'
import { href } from '@/lib/route'
import type { ChatMessage } from '@/hooks/useChatStream'
import { useRestoredTurn, type RestoredTurn } from '@/hooks/useRestoredTurn'
import { TurnNotes, TurnPending } from './RoutingInspector'
import { RunLink } from './RunLink'
import { Icon } from './Icon'

type PickSource = (s: Selection) => void
const LOG_POLLS = 5
const titles: Record<string, [string, string]> = {
  Trace: ['Trace', '轨迹'], Sources: ['Sources', '依据'], Retrieval: ['Retrieval', '检索'],
  Handoff: ['Handoff', '转人工'], Revisions: ['Revisions', '版本'],
  worker: ['Worker takeover', '工作实例接管'], degrade: ['Load shedding', '负载降级'], connection: ['Reconnecting', '重新连接'],
  understanding: ['Understand request', '理解问题'], gathering: ['Gather context', '收集资料'],
  turn_started: ['Receive request', '收到请求'], memory_loaded: ['Load memory', '读取记忆'],
  intent_voted: ['Identify intent', '识别意图'], prefetch_planned: ['Plan lookups', '规划查询'],
  tool_started: ['Start lookup', '开始查询'], tool_call: ['Call tool', '调用工具'], tool_result: ['Tool result', '工具结果'],
  model_call: ['Model call', '模型调用'], routed: ['Route request', '路由决策'], fact_proposed: ['Check facts', '核对事实'],
  agent_started: ['Start agent', '启动专家'], agent_fallback: ['Switch agent', '专家降级'],
  preamble_discarded: ['Discard preamble', '丢弃前言'], loop_ended: ['End tool loop', '结束工具循环'],
  loop_fallback: ['Tool loop fallback', '工具循环降级'], guard_replaced: ['Guardrails', '策略拦截'],
  agent_answered: ['Agent reply', '专家答复'], handoff: ['Request human review', '请求人工处理'],
  ticket_created: ['Create ticket', '创建工单'], turn_completed: ['Build reply', '生成答复'],
  turn_failed: ['Request failed', '请求失败'], turn_aborted: ['Cancelled', '已取消'], turn_abandoned: ['Interrupted', '执行中断'],
  review: ['Review draft', '审核草稿'], sql: ['Delegate to SQL agent', '委派给 SQL Agent'],
  knowledge: ['Search knowledge', '检索知识库'], correction: ['Retrieve missing evidence', '补检索'],
  rewrite: ['Rewrite query', '改写查询'], recall: ['Retrieve passages', '召回片段'], rerank: ['Rank and check evidence', '重排与证据检查'],
  routing: ['Route query', '查询路由'], retrieval: ['Retrieve schema', '检索表结构'], planning: ['Plan query', '规划查询'],
  generation: ['Generate SQL', '生成 SQL'], execution: ['Execute SQL', '执行 SQL'], repair: ['Repair SQL', '修复 SQL'], answering: ['Summarize results', '汇总结果'],
  ok: ['Completed', '已完成'], running: ['Running', '执行中'], failed: ['Failed', '失败'], unavailable: ['Unavailable', '不可用'],
  degraded: ['Degraded', '降级'], skipped: ['Skipped', '已跳过'], retried: ['Retried', '已重试'], empty: ['No results', '无结果'],
  unverified: ['Unverified', '未核实'], observed: ['Recorded', '已记录'], blocked: ['Blocked', '已拦截'], reused: ['Reused', '已复用'],
  input: ['Input', '输入'], output: ['Output', '输出'], reason: ['Reason', '决策依据'], field: ['Field', '字段'],
  value: ['Value', '值'], database: ['Database', '数据库'], as_of: ['As of', '数据时点'], row: ['Row', '行号'],
  source: ['Source', '来源'], status: ['Status', '状态'], notification: ['Notification', '通知'], evidence_ok: ['Sufficient evidence', '证据充分'],
  queued: ['Queued', '排队中'], pending: ['Pending', '待处理'], delivered: ['Delivered', '已投递'],
  case_applied: ['Applied to ticket', '已应用到工单'], case_version: ['Case version', '工单版本'],
  rules: ['Rules', '规则'], intent: ['Intent', '意图'], confidence: ['Confidence', '置信度'],
  agent: ['Agent', '执行智能体'], entities: ['Entities', '实体'], queries: ['Queries', '查询数'],
  candidates: ['Candidates', '候选数'], selected: ['Selected', '选中数'], round: ['Round', '轮次'],
  databases: ['Databases', '数据库'], outcome: ['Outcome', '结果'], version: ['Version', '版本'],
  purpose: ['Purpose', '用途'], tool: ['Tool', '工具'], model: ['Model', '模型'], usage: ['Usage', '用量'],
  from: ['From', '原助手'], to: ['To', '接管助手'], order_data: ['Look up orders', '查询订单'],
}
const label = (key: string, en: boolean) => titles[key]?.[en ? 0 : 1] ?? key.replaceAll('_', ' ')

function Pairs({ values }: { values: Fields }) {
  const en = useT().lang === 'en'
  return <dl className="xp-pairs">{Object.entries(values).map(([k, v]) =>
    v == null || v === '' || (Array.isArray(v) && !v.length) ? null :
      <div key={k}><dt>{label(k, en)}</dt><dd>{display(v)}</dd></div>)}</dl>
}
function Badge({ status }: { status: string }) {
  return <span className="xp-badge" data-status={status}>{label(status, useT().lang === 'en')}</span>
}

const details = ['input','intent','strategy','entities','primary','primary_agent','supporting','supporting_agents','confidence','domain_scores',
  'reason','reasons','rule','rules','from','to','agent','tool','actor','step','call_id','query','attempt','run_id','resumed_from','level','off','backlog',
  'knowledge','order_data','llm_unavailable','grounded','escalate','needs_clarification','first_token_ms','stop_reason','text_chars','sent_chars',
  'purpose','model','round','queries','candidates','merged','selected','reranked','evidence_ok','corrected','passages','mode','lookup_status',
  'database','databases','execution_status','outcome','evidence','usage','error_type','unavailable_reason','answer_origin',
  'answer_model_invoked','ticket_id','notification','case_version','case_applied','http','output']

function Timeline({ nodes, select, current }: { nodes: Node[]; select: PickSource; current: Section }) {
  const en = useT().lang === 'en'
  return <ol className="xp-steps">{nodes.map(n => {
    const f = n.fields
    const key = n.kind === 'retrieval_stage' ? String(f.phase) : n.kind === 'sql' && f.stage ? String(f.stage) : n.kind
    const subtitle = f.tool || f.primary || f.primary_agent || f.purpose || f.agent || f.intent || f.database
    return <li key={n.id}><details>
      <summary>
        <span className="xp-node" data-status={n.status} aria-label={label(n.status, en)}>
          {n.status === 'ok' ? <Icon name="check" size={14} /> : n.status === 'running' ? <span className="pulse" />
            : n.status === 'observed' ? '·' : n.status === 'skipped' ? '–' : n.status === 'retried' ? '↻' : '!'}
        </span>
        <span className="xp-name">{label(key, en)}{f.round === 2 && <small>{en ? 'Follow-up lookup' : '补检索'}</small>}
          {!!subtitle && <small>{display(subtitle)}</small>}</span>
        {!['ok','observed'].includes(n.status) ? <Badge status={n.status} />
          : n.ms != null && <small>{Math.round(n.ms)} ms</small>}
        <Icon name="right" size={14} />
      </summary>
      <div className="xp-detail">
        <Pairs values={{ status: label(n.status, en), ...Object.fromEntries(details.map(k => [k, f[k]])) }} />
        {n.section === 'SQL' && typeof f.run_id === 'string' && <RunLink runId={f.run_id} />}
        {n.section && current !== n.section && <button onClick={() => select({ section: n.section! })}>{label(n.section, en)} ↗</button>}
      </div>
    </details></li>
  })}</ol>
}

type AnswerProps = { message: ChatMessage; active?: string; select: PickSource }

// Only read projections the user has already opened. Do not fan out requests for the whole history.
export function CachedSources({ base, ...props }: AnswerProps & { base: string }) {
  const turn = useRestoredTurn(base, props.message, false)
  return turn.state === 'ready' ? <AnswerSources {...props} message={turn.message} /> : null
}

export function AnswerSources({ message, active, select }: AnswerProps) {
  const { sources, data } = evidence(message, useT().lang)
  const en = useT().lang === 'en'
  const ref = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (active) ref.current?.querySelector('[aria-pressed=true]')?.scrollIntoView?.({ block: 'nearest' })
  }, [active])
  if (!sources.length || !message.result) return null
  return <div ref={ref} className="answer-sources">
    {(data?.evidence_issues?.length || data?.has_risk || data?.outcome === 'unverified') ?
      <p>{en ? 'Needs verification' : '待核实'}</p> : null}
    {sources.map(s => <button key={s.id} aria-pressed={active === s.id} onClick={() => select({ section: 'Sources', source: s.id })}>
      <span>{s.doc && <Icon name="book" size={14} />}{s.label.replaceAll('_', ' ')}</span>
      <strong>{s.value}</strong><Icon name="right" size={14} />
    </button>)}
  </div>
}

function SourceCard({ source, select, hasSql }: { source: Source; select: PickSource; hasSql: boolean }) {
  const en = useT().lang === 'en'
  const { cell: c, doc: d } = source
  const exists = existsText(c?.value, c?.unit, en ? 'en' : 'zh')
  return <section className="xp-card">
    <h3>{d ? source.label : source.value}</h3>
    {d ? <>
      <Pairs values={{ source: d.doc_id, passage: d.passage + 1, version: d.policy?.version, as_of: d.policy_as_of, score: d.score, method: d.retrieval }} />
      {d.excerpt && <blockquote>{d.excerpt}</blockquote>}
      {d.doc_id && <a href={href.document(d.doc_id)}>{en ? 'Open document' : '打开文档'} ↗</a>}
    </> : <>
      <Pairs values={{ database: c.database, field: c.field, value: exists ?? c.value, unit: exists ? undefined : c.unit, row: typeof c.row_index === 'number' ? c.row_index + 1 : undefined,
        as_of: c.as_of, entity_keys: c.entity_keys, issues: c.issues, source_records: c.source_records }} />
      {hasSql && <button onClick={() => select({ section: 'SQL', source: source.id })}>{en ? 'View query' : '查看查询'} ↗</button>}
    </>}
  </section>
}

function SqlPanel({ message, selected, select }: { message: ChatMessage; selected?: Source; select: PickSource }) {
  const { data, sources } = evidence(message, useT().lang)
  const en = useT().lang === 'en'
  const id = data?.run_id || ''
  const run = useSqlRun(id)
  const log = useSqlRunEvents(id, run.data?.status === 'running', !!run.data?.persisted)
  const steps = data?.evidence_payload?.steps ?? []
  const ref = useRef<HTMLDivElement>(null)
  useEffect(() => {
    ref.current?.querySelector('.is-selected')?.scrollIntoView?.({ block: 'nearest' })
  }, [selected?.id])
  const queries = log.data?.events.filter(e => e.type === 'tool.sql') ?? []
  const unmatched = sources.filter(({ cell }) => cell && (typeof cell.step_index !== 'number'
    || !steps[cell.step_index] || steps[cell.step_index]?.database !== cell.database))
  const fieldLink = (s: Source) => <button className="xp-field" key={s.id} aria-pressed={s.id === selected?.id}
    onClick={() => select({ section: 'Sources', source: s.id })}>{s.label} · {s.value} ↗</button>
  return <div ref={ref}>
    <Pairs values={{ outcome: data?.outcome, execution_status: data?.execution_status, reasons: data?.reasons, issues: data?.evidence_issues }} />
    {!!run.data?.outcome?.repaired_steps && <Badge status="retried" />}
    {!!run.data?.outcome?.failed_steps && <Badge status="failed" />}
    {run.data && <Pairs values={{ status: run.data.status, repaired_steps: run.data.outcome?.repaired_steps,
      failed_steps: run.data.outcome?.failed_steps }} />}
    {steps.map((step, i) => {
      const matches = sources.filter(s => s.cell?.step_index === i && s.cell.database === step.database)
      return <section key={i} className={'xp-card' + (matches.some(s => s.id === selected?.id) ? ' is-selected' : '')}>
        <h3>{step.database} · {i + 1}</h3>
        {step.final_sql && <pre>{step.final_sql}</pre>}
        <Pairs values={{ success: step.success, rows: step.row_count, truncated: step.truncated }} />
        {matches.map(fieldLink)}
      </section>
    })}
    {queries.filter(e => e.attrs.status !== 'ok' || !steps.some(s => s.final_sql === e.attrs.sql && s.database === e.attrs.database)).map(e => <section key={e.seq} className="xp-card">
      <h3>{en ? 'Execution' : '执行'} #{e.seq} · {display(e.attrs.database)}</h3>
      <Badge status={e.attrs.status === 'error' ? 'failed' : String(e.attrs.status || 'observed')} />
      {typeof e.attrs.sql === 'string' && <pre>{e.attrs.sql}</pre>}
      <Pairs values={{ rows: e.attrs.row_count, error: e.attrs.error, duration_ms: e.attrs.duration_ms }} />
    </section>)}
    {run.isFetching || log.isFetching ? <p role="status">…</p> : (run.isError || log.isError || (!queries.length && !steps.length)) &&
      <p>{en ? 'SQL execution log unavailable.' : '暂无可用的 SQL 执行日志。'}</p>}
    {!!unmatched.length && <section className="xp-card">
      <h3>{en ? 'Fields without a linked query' : '未关联具体查询的字段'}</h3>
      {unmatched.map(fieldLink)}
    </section>}
    <RunLink runId={id} />
  </div>
}

function Handoff({ message, base }: { message: ChatMessage; base: string }) {
  const r = message.result
  const id = r?.ticket_id || message.ticketId || message.caseId
  const { operations } = usePermissions()
  const { caseId } = evidence(message)
  const live = useTicket(base, operations && !caseId ? id || undefined : undefined)
  const en = useT().lang === 'en'
  return <section className="xp-card">
    <h3>{id || (en ? 'No ticket ID recorded' : '未记录工单号')}</h3>
    <Pairs values={{ reason: r?.handoff_reason ?? live.data?.reason, status: live.data?.status ?? r?.ticket_status,
      notification: live.data?.notification?.status ?? r?.ticket_notification }} />
    {id && (caseId || operations) && <a href={caseId ? href.case(caseId) : href.ticket(id)}>{en ? 'Open ticket' : '打开工单'} ↗</a>}
  </section>
}

function Revisions({ message, base }: { message: ChatMessage; base: string }) {
  const en = useT().lang === 'en'
  const { caseId } = evidence(message)
  const review = message.result?.handoff_review
  const version = message.caseVersion ?? message.result?.case_version
  const query = useQuery({ queryKey: ['case-revisions', base, caseId], queryFn: () => caseApi.get(base, caseId!), enabled: !!caseId, retry: false, staleTime: 0 })
  return <>
    {review && <Pairs values={{ basis: review.basis, outcome: review.outcome, original_reason: review.original_handoff_reason }} />}
    {caseId && <a href={href.case(caseId)}>{caseId} ↗</a>}
    {query.isLoading && <p>…</p>}
    {query.isError && <p>{en ? 'Case history unavailable.' : '工单历史不可用。'}</p>}
    <Pairs values={{ version, case_applied: message.result?.case_applied, reason: message.result?.case_rejection }} />
    {query.data?.drafts.map(d => <section className={'xp-card' + (d.version === version ? ' is-selected' : '')} key={d.id}>
      <h3>v{d.version} · {d.status}</h3><p>{d.body}</p>
      <Pairs values={{ valid: d.valid, reason: d.invalid_reason, approved_by: d.approved_by }} />
    </section>)}
    {query.data?.events.map(e => <p key={e.id}>v{e.version} · {e.kind.replaceAll('_', ' ')}</p>)}
    {query.data && !query.data.events.length && !query.data.drafts.length && <p>{en ? 'No revisions yet.' : '暂无版本记录。'}</p>}
  </>
}

type TurnProps = { base: string; turnId: string; caseId?: string; caseVersion?: number }

function RecordedTurn({ base, turnId, caseId, caseVersion }: TurnProps) {
  const [selection, select] = useState<Selection>({ section: 'Trace' })
  const message: ChatMessage = { id: turnId, role: 'assistant', content: '', restored: true, turnId, caseId, caseVersion }
  const turn = useRestoredTurn(base, message)
  return <div className="ticket-turn">
    <SystemExplorer base={base} message={turn.state === 'ready' ? turn.message : message}
      selection={selection} select={select} restored={turn} />
  </div>
}

export function TurnExplorer(props: TurnProps) {
  const [open, setOpen] = useState(false)
  return <>
    <button className="btn btn-secondary" aria-expanded={open} onClick={() => setOpen(!open)}>
      <Icon name="nodes" size={15} /> System Explorer
    </button>
    {open && <RecordedTurn key={props.turnId} {...props} />}
  </>
}

export function SystemExplorer({ message, question, base, selection, select, restored, switcher }: {
  message: ChatMessage; question?: string; base: string; selection: Selection; select: PickSource
  restored?: RestoredTurn; switcher?: ReactNode
}) {
  const en = useT().lang === 'en'
  const id = message.result?.turn_id || message.meta?.turn_id || message.turnId
  const log = useQuery({
    queryKey: ['turn-events', base, id], enabled: !!id && !message.streaming && !message.restored,
    queryFn: async () => {
      const data = await api.turnEvents(base, id!)
      return data.turn_id === id ? data.events.filter(e => e.turn_id === id) : []
    },
    // The result frame arrives before the batched event writer flushes: a 404 or a log
    // without its terminal event right after a turn usually means "not written yet".
    retry: (count, error) => error instanceof ApiError && error.status === 404 && count < LOG_POLLS,
    retryDelay: count => Math.min(500 * 2 ** count, 4_000),
    refetchInterval: q => q.state.data && !logComplete(q.state.data) && q.state.dataUpdateCount < LOG_POLLS ? 1_000 : false,
    staleTime: q => logComplete(q.state.data) ? 30_000 : 0,
  })
  // A partial log would replace the complete live progress timeline, so only trust a finished one.
  const complete = logComplete(log.data)
  const nodes = buildTrace(message, complete || !message.progress?.length ? log.data : undefined, question)
  const tabs = sections(message, nodes)
  const section = tabs.includes(selection.section) ? selection.section : 'Trace'
  const { sources, knowledge, docs, data } = evidence(message, useT().lang)
  const selected = sources.find(s => s.id === selection.source) ?? sources[0]
  const choose = (s: Selection) => select({ source: selected?.id, ...s })
  return <div className="xp">
    {switcher}
    <div className="xp-tabs">{tabs.map(key => <button key={key} aria-pressed={key === section}
      onClick={() => choose({ section: key })}>{label(key, en)}</button>)}</div>
    <div className="xp-body scroll" key={section}>
      {restored && restored.state !== 'ready' && restored.state !== 'none' && <TurnPending turn={restored} />}
      {restored?.state === 'ready' && <TurnNotes {...restored} />}
      {section === 'Trace' && <>
        {message.result?.handoff_review?.outcome === 'replaced_by_verified_draft' &&
          <p>{en ? 'Guardrail checks apply to the replaced answer. The final draft uses verified evidence.' : '策略检查记录对应已替换的原答复，最终草稿使用已核验的依据。'}</p>}
        {log.isError && <p className="xp-muted">{en ? 'Event log unavailable. Showing the turn summary.' : '事件日志不可用，显示本轮摘要。'}</p>}
        <Timeline nodes={nodes} select={choose} current={section} />
        {!nodes.length && !log.isFetching && restored?.state !== 'loading' && <p>{en ? 'No trace recorded.' : '暂无轨迹。'}</p>}
      </>}
      {section === 'Sources' && (selected ? <>
        <div className="xp-chips">{sources.map(s => <button key={s.id} aria-pressed={s.id === selected.id}
          onClick={() => select({ section, source: s.id })}>{s.label.replaceAll('_', ' ')}</button>)}</div>
        <SourceCard source={selected} select={select} hasSql={!!(data?.run_id || data?.evidence_payload?.steps?.length)} />
      </> : <p>{en ? 'No sources recorded for this reply.' : '本轮没有可用的依据。'}</p>)}
      {section === 'SQL' && <SqlPanel message={message} selected={selected} select={select} />}
      {section === 'Retrieval' && <>
        <Pairs values={{ mode: knowledge?.mode, status: knowledge?.lookup_status, reranked: knowledge?.reranked,
          corrected: knowledge?.corrected, evidence_ok: knowledge?.evidence_ok, passages: docs.length }} />
        <Timeline nodes={nodes.filter(n => n.section === section)} select={choose} current={section} />
        {sources.filter(s => s.doc).map(s => <button key={s.id} className="xp-field"
          onClick={() => select({ section: 'Sources', source: s.id })}>{s.label} ↗</button>)}
      </>}
      {section === 'Handoff' && <Handoff message={message} base={base} />}
      {section === 'Revisions' && <Revisions message={message} base={base} />}
    </div>
  </div>
}
