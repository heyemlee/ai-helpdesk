/**
 * 运行页上工具循环（试用）的两种事件：每次工具调用一张卡片（loop.tool），循环结束一行总结（loop.finished）。
 *
 * 卡片：工具名、第几轮、结局、耗时；目的、SQL（折叠）、句柄和依赖、行数、是否截断。被交付前检查退回的，
 * 写出检查名、原因和探查结果。执行时还不知道会不会被交付：循环结束后按 loop.finished 的 delivered
 * 标成"答案"或"探索"（同审计的 kind）。字段的取法见 lib/sql/loopEvents.ts。
 */
import type { RunEvent } from '@/api/sql/types'
import { useSqlCatalog } from '@/api/sql/hooks'
import { useT } from '@/i18n'
import { sourceLabel } from '@/lib/sql/catalog'
import { formatDuration } from '@/lib/sql/format'
import { closedSet } from '@/lib/sql/labels'
import {
  readLoopFinished, readLoopTool, sqlVerdict, type LoopFinished, type LoopProbe, type LoopToolCall,
} from '@/lib/sql/loopEvents'
import { Chip, type Tone } from '../ui'
import { ServerText, SqlCode } from './shared'

const OUTCOME_TONES: Record<string, Tone> = {
  ok: 'success', accepted: 'success', dedup: 'neutral',
  refused: 'caution', rejected: 'caution', budget: 'caution', table_check: 'caution', self_comparison: 'caution',
  handle_error: 'caution', bad_arguments: 'caution', unknown_tool: 'caution',
  error: 'danger', denied: 'danger',
  skipped: 'neutral', too_many_calls: 'neutral', not_allowed: 'neutral',
}

const VERDICTS = { answer: 'sq.loop.kind.answer', explore: 'sq.loop.kind.explore' } as const
const SKIPPED = { budget: 'sq.loop.probe.skipped.budget', time: 'sq.loop.probe.skipped.time' } as const

const STOP_TONES: Record<string, Tone> = {
  submitted: 'success', forced_submit: 'caution', no_answer: 'warning', model_unavailable: 'danger',
}

/** 卡片标题旁的结局：交付了的（final 的 run_sql、submit）说交付的结局，别的说这次调用本身 */
const headline = (call: LoopToolCall) => call.submit || call.outcome

export function LoopToolCard({ event, ending }: { event: RunEvent; ending: LoopFinished | null }) {
  const { t, lang } = useT()
  const catalog = useSqlCatalog().data
  const call = readLoopTool(event)
  const outcome = headline(call)
  const verdict = sqlVerdict(call, ending)
  const refused = call.submit === 'refused' || call.outcome === 'refused'
  const facts = [
    call.handle ? t('sq.loop.handle', { handle: call.handle }) : '',
    call.dependsOn.length ? t('sq.loop.dependsOn', { handles: call.dependsOn.join(', ') }) : '',
    call.rows !== null ? t('sq.run.sql.rows', { n: call.rows }) : '',
    call.truncated ? t('sq.run.sql.truncated') : '',
    call.final && call.tool === 'run_sql' ? t('sq.loop.final') : '',
  ].filter(Boolean)

  return (
    <div className="sq-event sq-loop-card" data-tool={call.tool}>
      <div className="sq-event-head">
        <strong className="sq-loop-tool">{closedSet('sq.loop.tool', call.tool, t)}</strong>
        {call.turn !== null && <span>{t('sq.loop.turn', { n: call.turn })}</span>}
        {call.database && <span>{sourceLabel(catalog, call.database, lang)}</span>}
        {outcome && <Chip tone={OUTCOME_TONES[outcome] ?? 'neutral'}>{closedSet('sq.loop.outcome', outcome, t)}</Chip>}
        {verdict && <Chip tone={verdict === 'answer' ? 'info' : 'neutral'}>{t(VERDICTS[verdict])}</Chip>}
        {call.durationMs !== null && <span className="mono">{formatDuration(call.durationMs)}</span>}
      </div>
      {call.purpose && <p className="sq-loop-line"><span className="field-hint">{t('sq.loop.purpose')}</span> {call.purpose}</p>}
      {call.searchFor && (
        <p className="sq-loop-line"><span className="field-hint">{t('sq.loop.searchFor')}</span> {call.searchFor}</p>
      )}
      {call.newTables.length > 0 && (
        <p className="sq-loop-line field-hint">{t('sq.loop.newTables', { tables: call.newTables.join(', ') })}</p>
      )}
      {facts.length > 0 && <p className="sq-loop-line field-hint">{facts.join(' · ')}</p>}
      {call.submitting.length > 0 && (
        <p className="sq-loop-line field-hint">{t('sq.loop.delivers', { handles: call.submitting.join(', ') })}</p>
      )}
      {call.delivered.length > 0 && call.tool !== 'submit' && (
        <p className="sq-loop-line field-hint">{t('sq.loop.delivers', { handles: call.delivered.join(', ') })}</p>
      )}
      {call.sql && (
        <details className="sq-loop-sql">
          <summary>{t('sq.run.sql')}</summary>
          <SqlCode sql={call.sql} />
        </details>
      )}
      {refused && <Refusal checks={call.refusal} probes={call.probes} />}
      {!refused && call.probes.length > 0 && <Probes probes={call.probes} />}
      {call.flagged.length > 0 && (
        <p className="sq-loop-line field-hint">
          {t('sq.loop.flagged', { checks: call.flagged.map((check) => closedSet('sq.loop.check', check, t)).join(', ') })}
        </p>
      )}
      {call.note && <p className="sq-loop-line"><span className="field-hint">{t('sq.loop.note')}</span> {call.note}</p>}
    </div>
  )
}

/** 被交付前检查退回：每项检查的名字和原因，再列探查结果 */
function Refusal({ checks, probes }: { checks: string[]; probes: LoopProbe[] }) {
  const { t } = useT()
  return (
    <div className="note caution sq-loop-refusal" role="note">
      <strong>{t('sq.loop.refusedBy')}</strong>
      <ul className="sq-loop-list">
        {checks.map((check) => (
          <li key={check} data-check={check}>
            <strong>{closedSet('sq.loop.check', check, t)}</strong>
            {reasonKey(check) && <> · {t(reasonKey(check)!)}</>}
          </li>
        ))}
      </ul>
      {probes.length > 0 && <Probes probes={probes} />}
    </div>
  )
}

const REASONS = {
  result_truncated: 'sq.loop.reason.result_truncated',
  empty_result: 'sq.loop.reason.empty_result',
  aggregation_unrequested: 'sq.loop.reason.aggregation_unrequested',
  join_fanout: 'sq.loop.reason.join_fanout',
} as const

const reasonKey = (check: string) => (check in REASONS ? REASONS[check as keyof typeof REASONS] : null)

function Probes({ probes }: { probes: LoopProbe[] }) {
  const { t } = useT()
  return (
    <div className="sq-loop-probes">
      <span className="field-hint">{t('sq.loop.probes')}</span>
      <ul className="sq-loop-list">
        {probes.map((probe, index) => <li key={index}><ProbeLine probe={probe} /></li>)}
      </ul>
    </div>
  )
}

function ProbeLine({ probe }: { probe: LoopProbe }) {
  const { t } = useT()
  if (probe.skipped) {
    return <>{probe.skipped in SKIPPED
      ? t(SKIPPED[probe.skipped as keyof typeof SKIPPED])
      : `${t('sq.loop.probe.failed')} · ${probe.skipped}`}</>
  }
  if (probe.error) return <>{t('sq.loop.probe.failed')} <ServerText text={probe.error} /></>
  if (probe.kind === 'baseline') return <>{t('sq.loop.probe.baseline', { n: probe.count ?? 0 })}</>
  if (probe.kind === 'dropped') {
    return <span className="mono">{t('sq.loop.probe.dropped', { condition: probe.condition, n: probe.count ?? 0 })}</span>
  }
  if (probe.kind === 'fanout') {
    return (
      <>
        {probe.tables.map((entry) => t('sq.loop.probe.fanout', {
          table: entry.table, key: entry.key, rows: entry.rows ?? '—', distinct: entry.distinct ?? '—',
        })).join('；')}
        {probe.perGroup && <span className="field-hint"> · {t('sq.loop.probe.perGroup')}</span>}
      </>
    )
  }
  return <span className="mono">{JSON.stringify(probe.raw)}</span>
}

/** 循环结束：一行总结——停止原因、轮数、SQL 次数、退回次数（有探查再加探查次数） */
export function LoopFinishedLine({ event }: { event: RunEvent }) {
  const { t } = useT()
  const ending = readLoopFinished(event)
  const parts = [
    ending.turns !== null ? t('sq.loop.summary.turns', { n: ending.turns }) : '',
    ending.sqlRuns !== null ? t('sq.loop.summary.sql', { n: ending.sqlRuns }) : '',
    ending.refused !== null ? t('sq.loop.summary.refused', { n: ending.refused }) : '',
    ending.probeRuns ? t('sq.loop.summary.probes', { n: ending.probeRuns }) : '',
    ending.delivered.length ? t('sq.loop.delivers', { handles: ending.delivered.join(', ') }) : '',
  ].filter(Boolean)
  return (
    <div className="sq-loop-summary" data-stop={ending.stop}>
      <strong>{t('sq.loop.finished')}</strong>
      <Chip tone={STOP_TONES[ending.stop] ?? 'neutral'}>
        {closedSet('sq.loop.stop', ending.stop, t)}{ending.afterDelivery ? ` · ${t('sq.loop.afterDelivery')}` : ''}
      </Chip>
      <span className="field-hint">{parts.join(' · ')}</span>
    </div>
  )
}
