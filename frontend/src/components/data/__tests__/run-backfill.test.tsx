/**
 * 运行页上一步的回填说明：回放 ai-sql-agent/scripts/record_console_fixtures.py 录下的句柄回填那一问
 * （流水线跨库两步，规划和 SQL 按脚本出，不调模型；第 2 步展开第 1 步的 80 个 job_key）。
 *
 * - 第 2 步的执行那一行写一句「回填：句柄展开 80 个 job_key（来自第 1 步）」，在 SQL 卡片前面；
 * - 回填记录不再单独成一行"其他事件"，原始记录收在那一行的"细节"里；
 * - 结果被标记时用提醒色；字面量档、被扣住没执行的步骤不写、不多画空行。
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { ReactElement } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { render, screen, within } from '@/test/render'
import type { RunEvent, RunEventsPage } from '@/api/sql/types'
import catalog from '@/test/fixtures/sql/catalog.json'
import runBackfill from '@/test/fixtures/sql/run-backfill.json'
import runBackfillEvents from '@/test/fixtures/sql/run-backfill-events.json'
import { RunPage } from '../RunPage'

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })

function serve(events: RunEvent[]) {
  const page: RunEventsPage = { ...(runBackfillEvents as RunEventsPage), events }
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const path = url.replace(/\?.*$/, '')
    if (path === `/sql-api/runs/${runBackfill.run_id}`) return json(runBackfill)
    if (path === `/sql-api/runs/${runBackfill.run_id}/events`) return json(page)
    if (path === '/sql-api/catalog') return json(catalog)
    return json({ detail: 'not here' }, 404)
  }))
}

function show(ui: ReactElement, lang: 'en' | 'zh') {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(ui, { lang, wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider> })
}

const recorded = runBackfillEvents.events as RunEvent[]
const backfillOf = recorded.find((event) => event.type === 'pipeline.backfill')!

/** 第 n 步的执行那一行 */
function executionRow(container: HTMLElement, label: string, step: string): HTMLElement {
  const rows = [...container.querySelectorAll<HTMLElement>('.sq-timeline-row')]
  const row = rows.find((item) => {
    const head = item.querySelector('.sq-timeline-head')
    return head?.textContent?.includes(label) && head.textContent.includes(step)
  })
  expect(row, `${label} ${step}`).toBeTruthy()
  return row!
}

describe('运行页上的回填说明', () => {
  afterEach(() => { vi.unstubAllGlobals() })

  it('第 2 步的执行那一行：句柄展开了几个取值、来自第几步，写在 SQL 前面', async () => {
    serve(recorded)
    const { container } = show(<RunPage runId={runBackfill.run_id} />, 'zh')
    const line = await screen.findByText('回填：句柄展开 80 个 job_key（来自第 1 步）')
    const row = executionRow(container, '执行查询', '第 2 步')
    expect(row).toContainElement(line)
    expect(line).toHaveClass('sq-backfill')
    expect(line).not.toHaveClass('flagged')
    // 在 SQL 卡片前面：执行的 SQL 就是展开后的那一条
    const sql = row.querySelector('.sq-event')!
    expect(line.compareDocumentPosition(sql) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    // 只这一行：别的行没有回填说明，也没有"其他事件"和"不属于任何阶段"
    expect(container.querySelectorAll('.sq-backfill')).toHaveLength(1)
    expect(screen.queryByText('其他事件')).toBeNull()
    expect(screen.queryByText('不属于任何阶段')).toBeNull()
    // 原始记录（带占位符的模板）收在这一行的细节里
    const details = within(row).getByText('细节').closest('details')!
    expect(details.textContent).toContain('{{r1.job_key}}')
  })

  it('英文也是一行', async () => {
    serve(recorded)
    show(<RunPage runId={runBackfill.run_id} />, 'en')
    expect(await screen.findByText('Backfill: handle expanded into 80 job_key values (from step 1)')).toBeInTheDocument()
  })

  it('结果被标记时用提醒色；被扣住没执行的步骤（字面量档）不画空行', async () => {
    const flagged: RunEvent = { ...backfillOf, attrs: {
      ...backfillOf.attrs, path: 'flagged', reason: 'too_many_values', offered: {}, expanded: {},
      refused: { job_key: 'too_many_values' }, dropped: { job_key: 1240 } } }
    const held: RunEvent = { ...backfillOf, seq: backfillOf.seq + 1, step: 3, attrs: {
      ...backfillOf.attrs, source_step: 2, path: 'literal', expanded: {}, template: '', sql_bytes: 0 } }
    const events = recorded.flatMap((event) => (event === backfillOf ? [flagged, held] : [event]))
      .map((event, index) => ({ ...event, seq: index + 1 }))
    serve(events)
    const { container } = show(<RunPage runId={runBackfill.run_id} />, 'zh')
    const line = await screen.findByText('回填：job_key 有 1,240 个取值，超过上限，结果已标记')
    expect(line).toHaveClass('flagged')
    expect(executionRow(container, '执行查询', '第 2 步')).toContainElement(line)
    expect(container.querySelectorAll('.sq-backfill')).toHaveLength(1)
    expect(screen.queryByText('第 3 步')).toBeNull()
    expect(screen.queryByText('其他事件')).toBeNull()
  })
})
