/**
 * 工具循环的两种运行事件 → 运行页卡片要的字段。
 *
 * - `loop.tool`：每次工具调用一条，就是服务端的轨迹条目（ai-sql-agent 的 agent_loop.tool_event）：
 *   工具名、参数（purpose、final；SQL 在顶层 sql）、登记的句柄和依赖、结果、退回的检查名、探查、耗时。
 * - `loop.finished`：循环结束一条（agent_loop.report_finished）：停止原因、轮数、SQL 次数、退回和探查次数、
 *   交付的句柄。执行 SQL 的时候还不知道会不会被交付，哪条是答案、哪条只是探索，看这里的 delivered。
 *
 * attrs 是服务端的自由结构：只取认识的、类型对的，别的当没有，不报错。
 */
import type { RunEvent } from '@/api/sql/types'
import { numberAttr, stringAttr } from './runTimeline'

type Attrs = Record<string, unknown>

const isRecord = (value: unknown): value is Attrs => typeof value === 'object' && value !== null && !Array.isArray(value)

const stringList = (attrs: Attrs, key: string): string[] => {
  const value = attrs[key]
  if (typeof value === 'string') return value ? [value] : []
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string' && item !== '') : []
}

/** 一次探查（附录 A 的 probe）：空结果检查的基线和逐个去掉的条件、扇出检查数过的表 */
export type LoopProbe =
  | { kind: 'baseline'; count: number | null; error: string; skipped: string }
  | { kind: 'dropped'; condition: string; count: number | null; error: string; skipped: string }
  | {
      kind: 'fanout'
      tables: Array<{ table: string; key: string; rows: number | null; distinct: number | null }>
      perGroup: boolean
      error: string
      skipped: string
    }
  | { kind: 'other'; raw: Attrs; error: string; skipped: string }

function readProbe(record: Attrs): LoopProbe {
  const error = stringAttr(record, 'error')
  const skipped = stringAttr(record, 'skipped')
  if (record.baseline === true) return { kind: 'baseline', count: numberAttr(record, 'count'), error, skipped }
  if (typeof record.dropped === 'string') {
    return { kind: 'dropped', condition: record.dropped, count: numberAttr(record, 'count'), error, skipped }
  }
  if (Array.isArray(record.fanout)) {
    return {
      kind: 'fanout',
      tables: record.fanout.filter(isRecord).map((entry) => ({
        table: stringAttr(entry, 'table'), key: stringAttr(entry, 'key'),
        rows: numberAttr(entry, 'rows'), distinct: numberAttr(entry, 'distinct'),
      })),
      perGroup: record.per_group === true,
      error,
      skipped,
    }
  }
  return { kind: 'other', raw: record, error, skipped }
}

export interface LoopToolCall {
  tool: string
  turn: number | null
  /** 这次调用本身的结果：ok / error / denied / dedup / refused / accepted / skipped …… */
  outcome: string
  /** final 的 run_sql 和 submit：交付的结局（accepted / refused）；别的调用是空串 */
  submit: string
  isError: boolean
  purpose: string
  /** 模型写的 SQL（带 {{rK.列}}，执行的那条在同一步的 tool.sql 里） */
  sql: string
  database: string
  handle: string
  dependsOn: string[]
  rows: number | null
  truncated: boolean
  durationMs: number | null
  final: boolean
  /** 退回这次交付的检查名 */
  refusal: string[]
  /** 交付了的句柄（交付被接受时） */
  delivered: string[]
  /** 收尾轮不退回、只记下的检查名 */
  flagged: string[]
  probes: LoopProbe[]
  /** search_schema 的查询词和新看到的表 */
  searchFor: string
  newTables: string[]
  /** submit 要交付的句柄（参数） */
  submitting: string[]
  note: string
  /** 真执行过（或被权限拒掉）的 run_sql：kind = run_sql，同这条 SQL 的 tool.sql */
  ranSql: boolean
}

export function readLoopTool(event: RunEvent): LoopToolCall {
  const attrs = event.attrs
  const args = isRecord(attrs.args) ? attrs.args : {}
  const tool = stringAttr(attrs, 'tool')
  const outcome = stringAttr(attrs, 'outcome')
  return {
    tool,
    turn: numberAttr(attrs, 'turn') ?? event.step ?? null,
    outcome,
    submit: stringAttr(attrs, 'submit') || (tool === 'submit' ? outcome : ''),
    isError: attrs.is_error === true,
    purpose: stringAttr(args, 'purpose'),
    sql: stringAttr(attrs, 'sql') || stringAttr(args, 'sql'),
    database: stringAttr(attrs, 'database') || stringAttr(args, 'database'),
    handle: stringAttr(attrs, 'handle'),
    dependsOn: stringList(attrs, 'depends_on'),
    rows: numberAttr(attrs, 'row_count'),
    truncated: attrs.truncated === true,
    durationMs: numberAttr(attrs, 'duration_ms'),
    final: attrs.final === true || args.final === true,
    refusal: stringAttr(attrs, 'refusal').split(',').map((name) => name.trim()).filter(Boolean),
    delivered: stringList(attrs, 'delivered'),
    flagged: stringList(attrs, 'flagged'),
    probes: Array.isArray(attrs.probe) ? attrs.probe.filter(isRecord).map(readProbe) : [],
    searchFor: tool === 'search_schema' ? stringAttr(args, 'query') : '',
    newTables: stringList(attrs, 'new_tables'),
    submitting: tool === 'submit' ? stringList(args, 'handles') : [],
    note: stringAttr(attrs, 'note'),
    ranSql: stringAttr(attrs, 'kind') === 'run_sql',
  }
}

export interface LoopFinished {
  stop: string
  turns: number | null
  sqlRuns: number | null
  refused: number | null
  probeRuns: number | null
  delivered: string[]
  /** 答案步骤：最后一个交付的句柄 */
  answer: string
  /** 交付之后、转成步骤时模型才不可用 */
  afterDelivery: boolean
}

export function readLoopFinished(event: RunEvent): LoopFinished {
  const attrs = event.attrs
  const delivered = stringList(attrs, 'delivered')
  return {
    stop: stringAttr(attrs, 'stop'),
    turns: numberAttr(attrs, 'turns'),
    sqlRuns: numberAttr(attrs, 'sql_runs'),
    refused: numberAttr(attrs, 'refused'),
    probeRuns: numberAttr(attrs, 'probe_runs'),
    delivered,
    answer: stringAttr(attrs, 'answer') || (delivered[delivered.length - 1] ?? ''),
    afterDelivery: attrs.after_delivery === true,
  }
}

/** 这次 run 里循环的结局（没有 loop.finished 就是 null：流水线模式、还在跑、或者被取消了） */
export function loopEnding(events: RunEvent[]): LoopFinished | null {
  const finished = events.find((event) => event.type === 'loop.finished')
  return finished ? readLoopFinished(finished) : null
}

/**
 * 一条执行过的 run_sql 最后算什么：交付了的是答案（answer），没交付的是探索（explore），同审计的 kind。
 * 循环还没结束、或者这条没执行过 SQL，说不出来：空串。
 */
export function sqlVerdict(call: LoopToolCall, ending: LoopFinished | null): '' | 'answer' | 'explore' {
  if (!ending || !call.ranSql) return ''
  return call.handle && ending.delivered.includes(call.handle) ? 'answer' : 'explore'
}

export const isLoopEvent = (event: RunEvent) => event.type === 'loop.tool' || event.type === 'loop.finished'
