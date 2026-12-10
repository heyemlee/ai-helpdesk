/**
 * 运行页上一步的回填说明：`pipeline.backfill` 事件挂到哪一行、写成什么话。
 *
 * 录下来的那一问（ai-sql-agent/scripts/record_console_fixtures.py 的句柄回填那一问）是服务端真实的
 * 事件形状：第 2 步的回填记录在它的验证阶段结束之后才发，事件上没有阶段，只有步骤号。
 */
import { describe, expect, it } from 'vitest'
import type { RunEvent } from '@/api/sql/types'
import type { Lang } from '@/i18n'
import { CATALOG, type Key } from '@/i18n/catalog'
import runBackfillEvents from '@/test/fixtures/sql/run-backfill-events.json'
import { backfillLine } from '../backfill'
import { BACKFILL_EVENT, buildTimeline } from '../runTimeline'

/** 和 LangProvider 里的 t 同一套规则：缺键回英文、`单数|复数` 按 n 选、{变量} 替换 */
const tr = (lang: Lang) => (key: Key, vars?: Record<string, string | number>): string => {
  const text = (CATALOG[lang] as Record<string, string>)[key] ?? (CATALOG.en as Record<string, string>)[key] ?? key
  const forms = text.split('|')
  const raw = forms.length === 2 && typeof vars?.n === 'number' ? forms[vars.n === 1 ? 0 : 1]! : text
  return vars ? raw.replace(/\{(\w+)\}/g, (m, k: string) => (k in vars ? String(vars[k]) : m)) : raw
}

const events = runBackfillEvents.events as RunEvent[]
const recorded = events.find((event) => event.type === BACKFILL_EVENT)!
const zh = (attrs: Record<string, unknown>) => backfillLine(attrs, tr('zh'), 'zh')
const en = (attrs: Record<string, unknown>) => backfillLine(attrs, tr('en'), 'en')

/** 一条回填记录，字段同 ai-sql-agent 的 Text2SQLPipeline._backfill_record */
const record = (fields: Record<string, unknown>) => ({
  source_step: 1, path: 'literal', reason: '', offered: {}, expanded: {}, refused: {}, dropped: {},
  handle_error: null, placeholder_before_repair: false, template: '', sql_bytes: 0, ...fields,
})

describe('回填记录挂在哪一行', () => {
  it('录下来的那一问：挂到第 2 步的执行那一行，不再单独成一行"其他事件"', () => {
    expect(recorded).toMatchObject({ stage: '', step: 2 })
    const timeline = buildTimeline(events)
    // 每个阶段一行，没有多出来的零散行
    expect(timeline.rows).toHaveLength(events.filter((event) => event.type === 'stage.started').length)
    const holders = timeline.rows.filter((row) => row.backfill)
    expect(holders.map((row) => `${row.stage}#${row.step}`)).toEqual(['execution#2'])
    expect(holders[0]!.backfill).toBe(recorded)
    expect(timeline.rows.flatMap((row) => row.events).some((event) => event.type === BACKFILL_EVENT)).toBe(false)
  })

  it('这一步没有执行行就挂它的最后一行；一行都没有就单独成行；流水线跑两遍时各挂各的', () => {
    const mk = (seq: number, type: string, stage: string, step: number | null, attrs = {}): RunEvent =>
      ({ run_id: 'r', seq, ts: '', type, stage, step, attrs })
    const rawProjection = buildTimeline([
      mk(1, 'stage.started', 'sql_generation', 1),
      mk(2, BACKFILL_EVENT, 'sql_generation', 1, record({})),
      mk(3, 'stage.finished', 'sql_generation', 1, { status: 'error' }),
    ])
    expect(rawProjection.rows).toHaveLength(1)
    expect(rawProjection.rows[0]!.backfill?.seq).toBe(2)

    const held = buildTimeline([mk(1, 'stage.started', 'execution', 1), mk(2, 'stage.finished', 'execution', 1),
      mk(3, BACKFILL_EVENT, '', 2, record({ source_step: 1 }))])
    expect(held.rows.map((row) => [row.stage, row.step, row.backfill?.seq ?? null]))
      .toEqual([['execution', 1, null], ['', 2, 3]])

    const twice = buildTimeline([
      mk(1, 'stage.started', 'execution', 2), mk(2, 'stage.finished', 'execution', 2), mk(3, BACKFILL_EVENT, '', 2),
      mk(4, 'stage.started', 'execution', 2), mk(5, 'stage.finished', 'execution', 2), mk(6, BACKFILL_EVENT, '', 2),
    ])
    expect(twice.rows.map((row) => row.backfill?.seq)).toEqual([3, 6])
  })
})

describe('回填说明写成什么话', () => {
  it('录下来的那一问：句柄展开了几个取值、来自第几步', () => {
    expect(zh(recorded.attrs)).toEqual({ text: '回填：句柄展开 80 个 job_key（来自第 1 步）', flagged: false })
    expect(en(recorded.attrs)?.text).toBe('Backfill: handle expanded into 80 job_key values (from step 1)')
  })

  it('设计稿 §7.4 的两个例子，数字按千分位写', () => {
    const handle = record({ path: 'handle', offered: { order_no: 108 }, expanded: { 'r1.order_no': 108 } })
    expect(zh(handle)?.text).toBe('回填：句柄展开 108 个 order_no（来自第 1 步）')
    const tooMany = record({ path: 'flagged', reason: 'too_many_values',
      refused: { order_no: 'too_many_values' }, dropped: { order_no: 1240 } })
    expect(zh(tooMany)).toEqual({ text: '回填：order_no 有 1,240 个取值，超过上限，结果已标记', flagged: true })
    expect(en(tooMany)?.text).toBe('Backfill: order_no has 1,240 values, over the limit; result flagged')
  })

  it('开关关着时的记录（取值超过 50 个、没给句柄、这一步用到了）也说成超过上限', () => {
    // ai-sql-agent/tests/test_backfill_handles.py 里开关关着那一条的记录
    const off = record({ path: 'flagged', reason: 'too_many_values', refused: { job_key: 'too_many_values' },
      dropped: { job_key: 80 }, sql_bytes: 120 })
    expect(zh(off)?.text).toBe('回填：job_key 有 80 个取值，超过上限，结果已标记')
  })

  it('字面量档、没依赖上一步、被扣住没执行的步骤：不写', () => {
    expect(zh(record({ path: 'literal' }))).toBeNull()
    expect(zh(record({ path: 'none' }))).toBeNull()
    // 被扣住的步骤：回填来自紧挨着的上一步，给了句柄但没展开，记成 literal（tests/test_backfill_handles.py）
    expect(zh(record({ source_step: 2, path: 'literal', offered: { job_key: 80 } }))).toBeNull()
    expect(zh({})).toBeNull()
  })

  it('结果被标记的每种原因', () => {
    const flagged = (reason: string, fields: Record<string, unknown> = {}) =>
      zh(record({ path: 'flagged', reason, ...fields }))?.text
    expect(flagged('too_large', { refused: { order_no: 'too_large' }, dropped: { order_no: 900 } }))
      .toBe('回填：order_no 有 900 个取值，写进 SQL 太长，结果已标记')
    expect(flagged('unsupported_value', { refused: { payload: 'unsupported_value' }, dropped: { payload: 60 } }))
      .toBe('回填：payload 有写不进 SQL 的取值，结果已标记')
    expect(flagged('unsupported_dialect', { refused: { order_no: 'unsupported_dialect' }, dropped: { order_no: 70 } }))
      .toBe('回填：这一步的数据库用不了句柄，order_no 没有传过来，结果已标记')
    expect(flagged('truncated_source', { refused: { order_no: 'truncated_source' }, dropped: { order_no: 70 } }))
      .toBe('回填：第 1 步的结果被截断，取值可能不全，结果已标记')
    // 给了两列句柄，只展开了一列
    expect(flagged('not_used', { offered: { order_no: 108, job_no: 95 }, expanded: { 'r1.job_no': 95 } }))
      .toBe('回填：给了 order_no（108 个取值）的句柄，这一步没有用，结果已标记')
    expect(flagged('expand_failed', { offered: { order_no: 108 }, handle_error: 'unknown_column' }))
      .toBe('回填：句柄没能展开（unknown_column），这一步没有查成')
  })

  it('同一个原因的几列一起写；只列原因对得上的那几列', () => {
    const two = record({ path: 'flagged', reason: 'too_many_values',
      refused: { order_no: 'too_many_values', job_no: 'too_many_values', note: 'unsupported_value' },
      dropped: { order_no: 1240, job_no: 1100, note: 60 } })
    expect(zh(two)?.text).toBe('回填：order_no 有 1,240 个取值、job_no 有 1,100 个取值，超过上限，结果已标记')
    expect(en(two)?.text).toBe('Backfill: order_no has 1,240 values, job_no has 1,100 values, over the limit; result flagged')
    const handles = record({ path: 'handle', expanded: { 'r1.order_no': 108, 'r1.region': 1 } })
    expect(en(handles)?.text).toBe('Backfill: handle expanded into 108 order_no values, 1 region value (from step 1)')
  })

  it('认不出的原因、对不上的字段：退回笼统的一句，不编', () => {
    const generic = (fields: Record<string, unknown>) => zh(record({ path: 'flagged', ...fields }))?.text
    expect(generic({ reason: 'something_new' })).toBe('回填：结果已标记（something_new）')
    // 没有 dropped（数不知道）：说不出有几个取值
    expect(generic({ reason: 'too_many_values', refused: { order_no: 'too_many_values' }, dropped: undefined }))
      .toBe('回填：结果已标记（too_many_values）')
    expect(generic({ reason: 'expand_failed' })).toBe('回填：结果已标记（expand_failed）')
    expect(generic({ reason: '' })).toBe('回填：结果已标记（—）')
    expect(zh(record({ path: 'handle', expanded: 'r1.order_no' }))).toBeNull()
  })
})
