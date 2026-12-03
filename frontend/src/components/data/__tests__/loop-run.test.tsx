/**
 * 运行页上的工具循环（试用）：回放 ai-sql-agent/scripts/record_console_fixtures.py 录下的循环模式那一问
 * （控制台按请求切到 loop，工具循环按脚本出牌，不调模型）。
 *
 * - 每次工具调用一张卡片：工具名（中文）、目的、句柄和依赖、行数；SQL 收在折叠里；
 * - final 交付被退回的那张写出检查名、中文原因和探查结果；
 * - 循环结束一行总结：停止原因（中文）、轮数、SQL 次数、退回次数；
 * - 执行过的 SQL 按 loop.finished 的 delivered 标"答案"或"探索"；运行摘要里写这次实际用的模式；
 * - 认不出的事件照旧原样显示。
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { ReactElement } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { render, screen, waitFor, within } from '@/test/render'
import type { RunEventsPage } from '@/api/sql/types'
import catalog from '@/test/fixtures/sql/catalog.json'
import run from '@/test/fixtures/sql/run.json'
import runEvents from '@/test/fixtures/sql/run-events.json'
import runLoop from '@/test/fixtures/sql/run-loop.json'
import runLoopEvents from '@/test/fixtures/sql/run-loop-events.json'
import { RunPage } from '../RunPage'

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })

function serve(record: { run_id: string }, events: RunEventsPage) {
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const path = url.replace(/\?.*$/, '')
    if (path === `/sql-api/runs/${record.run_id}`) return json(record)
    if (path === `/sql-api/runs/${record.run_id}/events`) return json(events)
    if (path === '/sql-api/catalog') return json(catalog)
    return json({ detail: 'not here' }, 404)
  }))
}

function show(ui: ReactElement, lang: 'en' | 'zh') {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(ui, { lang, wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider> })
}

const loopTools = runLoopEvents.events.filter((event) => event.type === 'loop.tool')
const sqlOf = (index: number) => loopTools[index]!.attrs.sql as string

async function cardsOf(container: HTMLElement, count: number): Promise<HTMLElement[]> {
  await waitFor(() => expect(container.querySelectorAll('.sq-loop-card')).toHaveLength(count))
  return [...container.querySelectorAll<HTMLElement>('.sq-loop-card')]
}

describe('一次循环模式的查询', () => {
  afterEach(() => { vi.unstubAllGlobals() })

  it('每次工具调用一张卡片：工具名、目的、句柄和依赖、行数，SQL 收在折叠里', async () => {
    serve(runLoop, runLoopEvents as RunEventsPage)
    const { container } = show(<RunPage runId={runLoop.run_id} />, 'zh')
    expect(await screen.findByRole('heading', { level: 3, name: runLoop.query })).toBeInTheDocument()

    // 录的那一问调了四次工具，四张卡片，顺序同调用顺序
    const cards = await cardsOf(container, loopTools.length)
    expect(cards.map((card) => card.dataset.tool)).toEqual(loopTools.map((event) => event.attrs.tool))
    expect(within(cards[0]!).getByText('查表结构')).toBeInTheDocument()
    expect(within(cards[0]!).getByText('采购单 到货状态 金额')).toBeInTheDocument()

    const first = cards[1]!
    expect(within(first).getByText('执行 SQL')).toBeInTheDocument()
    expect(within(first).getByText('第 2 轮')).toBeInTheDocument()
    expect(within(first).getByText('超出预算的项目')).toBeInTheDocument()
    expect(within(first).getByText('结果 r1 · 3 行')).toBeInTheDocument()
    const folded = first.querySelector('details.sq-loop-sql') as HTMLDetailsElement
    expect(folded.open).toBe(false)
    expect(within(folded).getByText(sqlOf(1), { normalizer: (text) => text })).toBeInTheDocument()

    // 依赖前一个结果的 SQL：写出依赖的句柄
    expect(within(cards[3]!).getByText('结果 r3 · 依赖 r1 · 2 行 · 作为答案提交')).toBeInTheDocument()
    expect(within(cards[3]!).getByText('已交付')).toBeInTheDocument()
    // 被退回的那次也是带 final 提交的：写「提交」不写「交付」，交没交成看标签
    expect(within(cards[2]!).getByText('结果 r2 · 依赖 r1 · 0 行 · 作为答案提交')).toBeInTheDocument()
    expect(within(cards[2]!).queryByText('已交付')).toBeNull()
  })

  it('被交付前检查退回：检查名、中文原因、探查结果', async () => {
    serve(runLoop, runLoopEvents as RunEventsPage)
    const { container } = show(<RunPage runId={runLoop.run_id} />, 'zh')
    const refused = (await cardsOf(container, loopTools.length))[2]!

    expect(within(refused).getByText('被退回')).toBeInTheDocument()
    const note = within(refused).getByRole('note')
    expect(within(note).getByText('交付前检查退回')).toBeInTheDocument()
    const check = note.querySelector('[data-check="empty_result"]') as HTMLElement
    expect(check).toHaveTextContent('结果为空 · 带筛选条件却查出 0 行，可能是取值写错了。')
    // 探查：逐个去掉 WHERE 条件各数一次——去掉状态条件就有 7 行，说明是状态值写错了
    expect(within(note).getByText('探查')).toBeInTheDocument()
    expect(within(note).getByText("去掉 po_status = '已到货'：7 行")).toBeInTheDocument()
    expect(within(note).getByText(/^去掉 job_no IN \(.+\)：0 行$/)).toBeInTheDocument()
  })

  it('循环结束一行总结；执行过的 SQL 按交付结果标答案或探索；摘要里写实际用的模式', async () => {
    serve(runLoop, runLoopEvents as RunEventsPage)
    const { container } = show(<RunPage runId={runLoop.run_id} />, 'zh')
    const cards = await cardsOf(container, loopTools.length)

    const summary = container.querySelector('.sq-loop-summary') as HTMLElement
    expect(summary.dataset.stop).toBe('submitted')
    expect(within(summary).getByText('循环结束')).toBeInTheDocument()
    expect(within(summary).getByText('已交付')).toBeInTheDocument()
    expect(summary).toHaveTextContent('4 轮 · 3 次 SQL · 退回 1 次 · 探查 2 次 · 交付 r1, r3')

    // r1、r3 交付了（答案），r2 被退回、没交付（探索）；查表结构不是 SQL，不标
    expect(within(cards[1]!).getByText('答案')).toBeInTheDocument()
    expect(within(cards[2]!).getByText('探索')).toBeInTheDocument()
    expect(within(cards[3]!).getByText('答案')).toBeInTheDocument()
    expect(within(cards[0]!).queryByText(/答案|探索/)).toBeNull()

    // 新阶段也有中文名；运行摘要里是这次实际用的模式
    expect(screen.getAllByText('交付前探查结果').length).toBeGreaterThan(0)
    expect(screen.getAllByText('补查表结构').length).toBeGreaterThan(0)
    const mode = screen.getByText('模式').closest('.kv') as HTMLElement
    expect(within(mode).getByText('循环（试用）')).toBeInTheDocument()
  })

  it('英文界面：工具名、停止原因同样翻成人话', async () => {
    serve(runLoop, runLoopEvents as RunEventsPage)
    const { container } = show(<RunPage runId={runLoop.run_id} />, 'en')
    const cards = await cardsOf(container, loopTools.length)
    expect(within(cards[0]!).getByText('Look up tables')).toBeInTheDocument()
    expect(within(cards[2]!).getByText('Sent back by a delivery check')).toBeInTheDocument()
    expect(within(cards[2]!).getByText(/^Empty result$/)).toBeInTheDocument()
    const summary = container.querySelector('.sq-loop-summary') as HTMLElement
    expect(summary).toHaveTextContent('Tool loop finished')
    expect(summary).toHaveTextContent('4 turns · 3 SQL runs · 1 sent back · 2 probes')
  })

  it('认不出的停止原因、检查名原样显示；认不出的事件照旧显示原始内容', async () => {
    const events = runLoopEvents.events.map((event) => {
      if (event.type === 'loop.finished') return { ...event, attrs: { ...event.attrs, stop: 'brand_new_stop' } }
      if (event.type === 'loop.tool' && event.attrs.submit === 'refused') {
        return { ...event, attrs: { ...event.attrs, refusal: 'empty_result,brand_new_check' } }
      }
      return event
    })
    const unknown = { run_id: runLoop.run_id, seq: 999, ts: runLoopEvents.events[0]!.ts, type: 'loop.something_new',
      stage: '', step: null, attrs: { surprise: 'still shown' } }
    serve(runLoop, { ...runLoopEvents, events: [...events, unknown] } as RunEventsPage)
    const { container } = show(<RunPage runId={runLoop.run_id} />, 'zh')
    await cardsOf(container, loopTools.length)

    expect((container.querySelector('.sq-loop-summary') as HTMLElement).dataset.stop).toBe('brand_new_stop')
    expect(within(container.querySelector('.sq-loop-summary') as HTMLElement).getByText('Brand new stop')).toBeInTheDocument()
    expect(container.querySelector('[data-check="brand_new_check"]')).toHaveTextContent('Brand new check')
    expect(screen.getByText(/still shown/)).toBeInTheDocument()
  })

  it('流水线模式的查询：没有循环卡片，摘要写流水线', async () => {
    serve(run, runEvents as RunEventsPage)
    const { container } = show(<RunPage runId={run.run_id} />, 'zh')
    expect(await screen.findByRole('heading', { level: 3, name: run.query })).toBeInTheDocument()
    await waitFor(() => expect(container.querySelector('.sq-timeline')).not.toBeNull())
    expect(container.querySelector('.sq-loop-card, .sq-loop-summary')).toBeNull()
    const mode = screen.getByText('模式').closest('.kv') as HTMLElement
    expect(within(mode).getByText('流水线')).toBeInTheDocument()
  })
})
