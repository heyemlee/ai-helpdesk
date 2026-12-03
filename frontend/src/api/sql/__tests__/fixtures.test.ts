import { describe, expect, it } from 'vitest'
import type { HistoryResponse, QueryResponse } from '../generated'
import type {
  Catalog, CatalogTable, FeedbackStats, Readiness, RowsPage, RunEventsPage, RunRecord, SchemaStatus, TableProfile, WhoAmI,
} from '../types'
import catalog from '@/test/fixtures/sql/catalog.json'
import feedbackStats from '@/test/fixtures/sql/feedback-stats.json'
import history from '@/test/fixtures/sql/history.json'
import profile from '@/test/fixtures/sql/profile.json'
import query from '@/test/fixtures/sql/query.json'
import queryLoop from '@/test/fixtures/sql/query-loop.json'
import readyz from '@/test/fixtures/sql/readyz.json'
import rows from '@/test/fixtures/sql/rows.json'
import rowsFiltered from '@/test/fixtures/sql/rows-filtered.json'
import run from '@/test/fixtures/sql/run.json'
import runEvents from '@/test/fixtures/sql/run-events.json'
import runLoop from '@/test/fixtures/sql/run-loop.json'
import runLoopEvents from '@/test/fixtures/sql/run-loop-events.json'
import schemaStatus from '@/test/fixtures/sql/schema-status.json'
import table from '@/test/fixtures/sql/table.json'
import whoami from '@/test/fixtures/sql/whoami.json'

/**
 * 手写的类型（types.ts）对得上 SQL Agent 真实的响应。
 *
 * 夹具由 ai-sql-agent/scripts/record_console_fixtures.py 在进程里录：演示库、Mock 模型，全程离线。
 * 下面每一行赋值都由类型检查把关（tsc -b 也检查测试文件）：服务端改了格式、夹具一重录，这里就编译不过。
 * 运行时再核几样关系，确认夹具本身是一次完整的、彼此对得上的录制。
 */
const typed = {
  catalog: catalog satisfies Catalog,
  table: table satisfies CatalogTable,
  rows: rows satisfies RowsPage,
  rowsFiltered: rowsFiltered satisfies RowsPage,
  profile: profile satisfies TableProfile,
  whoami: whoami satisfies WhoAmI,
  run: run satisfies RunRecord,
  runEvents: runEvents satisfies RunEventsPage,
  history: history satisfies HistoryResponse,
  query: query.response satisfies QueryResponse,
  runLoop: runLoop satisfies RunRecord,
  runLoopEvents: runLoopEvents satisfies RunEventsPage,
  // 循环那一问的 /query 响应不在这里过类型：两步的 column_metadata 键不同，TS 推断 JSON 数组时给缺的键
  // 补上 `?: undefined`，过不了 Record 的索引签名（推断的毛病，不是格式变了）。类型由上面 query 那一份
  // 把关，下面在运行时核它和流水线那一问的字段一样
  feedbackStats: feedbackStats satisfies FeedbackStats,
  schemaStatus: schemaStatus satisfies SchemaStatus,
  readyz: readyz satisfies Readiness,
}

describe('录下来的 SQL Agent 响应', () => {
  it('历史里的 run_id 在运行记录里找得到，/query 的 X-Run-Id 就是那次 run', () => {
    expect(typed.run.run_id).toBe(query.run_id)
    expect(typed.history.items?.map((item) => item.run_id)).toContain(query.run_id)
    expect(typed.runEvents.run_id).toBe(query.run_id)
  })

  it('事件日志从 run.started 开始、到 run.finished 结束，序号连续', () => {
    const events = typed.runEvents.events
    expect(events[0]!.type).toBe('run.started')
    expect(events[events.length - 1]!.type).toBe('run.finished')
    expect(events.map((event) => event.seq)).toEqual(events.map((_, index) => index + 1))
    expect(events.some((event) => event.type === 'tool.sql')).toBe(true)
  })

  it('录制用的是控制台那把管理员 Key 的身份', () => {
    expect(typed.whoami.identity).toMatchObject({ caller: 'console', is_admin: true })
    expect(typed.catalog.identity).toEqual(typed.whoami.identity)
  })

  it('默认部署：这个身份不能按请求切模式，服务端默认是流水线；流水线的 run 里没有循环事件', () => {
    expect(typed.whoami.identity.can_choose_mode).toBe(false)
    expect(typed.whoami.service.agent_mode).toBe('pipeline')
    expect(typed.catalog.service.agent_mode).toBe('pipeline')
    expect(typed.run.outcome?.mode).toBe('pipeline')
    const events = typed.runEvents.events
    expect(events.some((event) => event.type.startsWith('loop.'))).toBe(false)
    // 流水线模式的 tool.sql 和以前一字不差：没有 kind
    expect(events.filter((event) => event.type === 'tool.sql').every((event) => !('kind' in event.attrs))).toBe(true)
  })

  it('循环模式那一问：运行记录写着 loop；每次工具调用一条 loop.tool，最后一条 loop.finished', () => {
    expect(typed.runLoop.run_id).toBe(queryLoop.run_id)
    expect(typed.runLoopEvents.run_id).toBe(queryLoop.run_id)
    expect(typed.runLoop.outcome?.mode).toBe('loop')

    const events = typed.runLoopEvents.events
    const tools = events.filter((event) => event.type === 'loop.tool')
    const finished = events.filter((event) => event.type === 'loop.finished')
    expect(finished).toHaveLength(1)
    expect(finished[0]!.attrs.turns).toBe(tools.length)
    expect(tools.map((event) => event.attrs.turn)).toEqual(tools.map((_, index) => index + 1))
    // loop.* 不在任何阶段里；loop.finished 在 run.finished 之前、所有工具调用之后
    expect([...tools, ...finished].every((event) => event.stage === '')).toBe(true)
    expect(events[events.length - 2]).toBe(finished[0])
    // 执行 SQL 的来源：模型的 run_sql、交付前检查的探查
    const kinds = events.filter((event) => event.type === 'tool.sql').map((event) => event.attrs.kind)
    expect(new Set(kinds)).toEqual(new Set(['run_sql', 'probe']))
    expect(kinds.filter((kind) => kind === 'probe')).toHaveLength(finished[0]!.attrs.probe_runs as number)
  })

  it('/query 的响应体不因模式变化：循环那一问和流水线那一问的字段一样，没有 mode', () => {
    expect(Object.keys(queryLoop.response).sort()).toEqual(Object.keys(typed.query).sort())
    expect('mode' in queryLoop.response).toBe(false)
    const stepKeys = (steps: object[]) => [...new Set(steps.flatMap((step) => Object.keys(step)))].sort()
    expect(stepKeys(queryLoop.response.step_logs)).toEqual(stepKeys(typed.query.step_logs ?? []))
  })
})
