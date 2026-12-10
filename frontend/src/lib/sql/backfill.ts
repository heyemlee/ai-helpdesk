/**
 * 一步的回填记录（`pipeline.backfill` 运行事件）→ 运行页上这一步的一行回填说明。
 *
 * 服务端的记录（ai-sql-agent 的 `Text2SQLPipeline._backfill_record`）：source_step（回填来自第几步）、
 * path（none / literal / handle / flagged）、reason（flagged 的原因码）、offered（给了句柄的列和
 * 取值数）、expanded（最终 SQL 展开了哪些引用，如 `r1.order_no`，和展开成几个取值）、refused（没拿到
 * 全部取值的列和原因）、dropped（这些列去重后各有几个取值）、handle_error（展开失败的报错码）。
 *
 * 只写两种：走了句柄的（展开成几个取值、来自第几步），和结果被标记的（为什么）。字面量档不写：执行的
 * SQL 里就是那个 IN 列表，SQL 卡片上看得到；没依赖上一步的（none）也不写。被扣住没执行的步骤只会
 * 记成这两档（它不展开，也不判标记），所以不会多出一句说错的话。
 *
 * attrs 是服务端的自由结构：要用的字段缺了、类型不对，就退回笼统的一句或者不写，不编。原始记录在
 * 这一行的"细节"里。
 */
import type { Lang } from '@/i18n'
import type { Key } from '@/i18n/catalog'
import { formatCount } from './format'
import { numberAttr, stringAttr } from './runTimeline'

type Attrs = Record<string, unknown>
type T = (key: Key, vars?: Record<string, string | number>) => string

export interface BackfillLine {
  text: string
  /** 结果被标记了（path = flagged） */
  flagged: boolean
}

/** {列: 个数} 形状的字段，只留个数是数字的 */
function counts(attrs: Attrs, key: string): Array<[string, number]> {
  const value = attrs[key]
  if (typeof value !== 'object' || value === null || Array.isArray(value)) return []
  return Object.entries(value).filter((entry): entry is [string, number] =>
    typeof entry[1] === 'number' && Number.isFinite(entry[1]))
}

/** 因为这个原因没拿到全部取值的列（refused），带上它去重后的取值数（dropped）；数不知道的不算 */
function refusedFor(attrs: Attrs, reason: string): Array<[string, number]> {
  const refused = attrs.refused
  if (typeof refused !== 'object' || refused === null || Array.isArray(refused)) return []
  const dropped = new Map(counts(attrs, 'dropped'))
  return Object.entries(refused)
    .filter(([column, code]) => code === reason && dropped.has(column))
    .map(([column]) => [column, dropped.get(column)!])
}

export function backfillLine(attrs: Attrs, t: T, lang: Lang): BackfillLine | null {
  const step = numberAttr(attrs, 'source_step')
  const path = stringAttr(attrs, 'path')
  const sep = t('sq.explore.listSep')
  // 被拒、给了句柄的列都超过 50 个取值，英文不用单数；只有展开的引用可能是 1 个（模型引用了没给句柄的小列）
  const join = (columns: Array<[string, number]>, key: Key, one: Key = key) =>
    columns.map(([column, n]) => t(n === 1 ? one : key, { count: formatCount(n, lang), column })).join(sep)

  if (path === 'handle') {
    // 引用写成 r<步骤>.<列>：说明里只写列名，来自第几步另说
    const expanded = counts(attrs, 'expanded').map(([reference, n]): [string, number] => [reference.replace(/^r\d+\./, ''), n])
    if (!expanded.length || step === null) return null
    const items = join(expanded, 'sq.run.backfill.handle.item', 'sq.run.backfill.handle.itemOne')
    return { text: t('sq.run.backfill.handle', { step, items }), flagged: false }
  }
  if (path !== 'flagged') return null

  const reason = stringAttr(attrs, 'reason')
  const flagged = (text: string): BackfillLine => ({ text, flagged: true })
  if (reason === 'too_many_values' || reason === 'too_large') {
    const columns = refusedFor(attrs, reason)
    const key: Key = reason === 'too_many_values' ? 'sq.run.backfill.too_many_values' : 'sq.run.backfill.too_large'
    if (columns.length) return flagged(t(key, { items: join(columns, 'sq.run.backfill.values.item') }))
  } else if (reason === 'unsupported_value' || reason === 'unsupported_dialect') {
    const columns = refusedFor(attrs, reason).map(([column]) => column)
    const key: Key = reason === 'unsupported_value' ? 'sq.run.backfill.unsupported_value' : 'sq.run.backfill.unsupported_dialect'
    if (columns.length) return flagged(t(key, { columns: columns.join(sep) }))
  } else if (reason === 'truncated_source') {
    if (step !== null) return flagged(t('sq.run.backfill.truncated_source', { step }))
  } else if (reason === 'not_used') {
    // 给了句柄、最终 SQL 却没展开的列
    const expanded = new Set(counts(attrs, 'expanded').map(([reference]) => reference))
    const unused = counts(attrs, 'offered').filter(([column]) => !expanded.has(`r${step}.${column}`))
    if (unused.length && step !== null) {
      return flagged(t('sq.run.backfill.not_used', { items: join(unused, 'sq.run.backfill.not_used.item') }))
    }
  } else if (reason === 'expand_failed') {
    const error = stringAttr(attrs, 'handle_error')
    if (error) return flagged(t('sq.run.backfill.expand_failed', { error }))
  }
  return flagged(t('sq.run.backfill.flagged', { reason: reason || '—' }))
}
