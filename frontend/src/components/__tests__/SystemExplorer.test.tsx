import { afterAll, afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { useState } from 'react'
import userEvent from '@testing-library/user-event'
import { fireEvent, render, screen, within, waitFor } from '@/test/render'
import { fixture, fixtureJson } from '@/test/fixtures'
import type { TurnProjection, TurnEvent } from '@/api/types'
import { applyStreamEvent, withTurn, type ChatMessage } from '@/hooks/useChatStream'
import { api, ApiError, caseApi } from '@/api/client'
import { buildTrace, evidence, sections, type Selection } from '@/lib/explorer'
import App from '@/App'
import { SystemExplorer, AnswerSources } from '../SystemExplorer'

const answer = fixtureJson<TurnProjection>('turns/turn-answered.json')
const handoff = fixtureJson<TurnProjection>('turns/turn-handoff.json')
const empty: ChatMessage = { id: 'a', role: 'assistant', content: '' }

function Harness({ m }: { m: ChatMessage }) {
  const [selection, select] = useState<Selection>({ section: 'Trace' })
  return <>
    <AnswerSources message={m} select={select} active={selection.source} />
    <SystemExplorer base="/api" message={m} selection={selection} select={select} />
  </>
}

function show(view: React.ReactElement, role = 'admin') {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={client}>{view}</QueryClientProvider>, { lang: 'en', role })
}

beforeEach(() => {
  vi.spyOn(api, 'turnEvents').mockImplementation(async (_, id) => ({ turn_id: id, events: [] }))
})
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals() })

describe('System Explorer', () => {
  it('uses a single row for concurrent retrieval start/end frames and discards stale worker evidence', () => {
    const p = { stage: 'helpdesk.retrieval', label: '召回', phase: 'recall', round: 2 }
    let m = applyStreamEvent({ ...empty, streaming: true }, { event: 'progress', data: { ...p, status: 'running' } })
    expect(buildTrace(m)[0]?.status).toBe('running')
    m = applyStreamEvent(m, { event: 'progress', data: { stage: 'repair', label: 'retry' } })
    m = applyStreamEvent(m, { event: 'progress', data: { ...p, status: 'unavailable' } })
    expect(buildTrace(m).map(n => n.status)).toEqual(['unavailable', 'retried'])
    expect(sections(m, buildTrace(m))).toEqual(['Trace','Sources','SQL','Retrieval'])
    m = applyStreamEvent({ ...m, meta: answer.meta }, { event: 'attempt',
      data: { attempt: 2, reclaimed: true, run_id: 'r', degrade: { level: 1, off: ['tool_loop'], threshold: 5, backlog: 7 } } })
    expect(evidence(m).sources).toHaveLength(0)
    expect(buildTrace(m).map(n => n.status)).toEqual(['retried','degraded','running'])
  })

  it('separates a failed turn, skipped delegation, blocked claim and model outage from human handoff', () => {
    expect(buildTrace({ ...empty, error: 'network' }).at(-1)?.status).toBe('failed')
    const m: ChatMessage = { ...empty, meta: { business_data: { attempted: false, outcome: 'skipped' } },
      result: { service_unavailable: true, policy_violations: [{ rule: 'price', reason: 'rule', sentence: '', label: '', evidence: '' }] } }
    const nodes = buildTrace(m)
    expect(nodes.map(n => n.status)).toEqual(['skipped','blocked','unavailable'])
    expect(sections(m, nodes)).toEqual(['Trace', 'Sources'])
  })

  it('keeps rejected Case results and failed checks distinct from completed replies', () => {
    const m = { ...empty, result: { case_id: 'c', case_applied: false, case_rejection: 'human_control' } }
    expect(buildTrace(m).at(-1)).toMatchObject({ status: 'skipped', fields: { reason: 'human_control' } })
    const events = [
      { turn_id: 't', seq: 1, type: 'prefetch_planned', data: { skipped: 'model_unavailable' } },
      { turn_id: 't', seq: 2, type: 'guard_replaced', data: { rules: ['price'] },
        body: { violations: [{ reason: 'missing evidence', sentence: 'private rejected draft' }] } },
      { turn_id: 't', seq: 3, type: 'turn_completed', data: { case_applied: false } },
    ]
    const nodes = buildTrace({ ...m, result: { ...m.result, case_rejection: 'service_unavailable' } }, events)
    expect(nodes.map(n => n.status)).toEqual(['skipped', 'blocked', 'unavailable'])
    expect(nodes[1]?.fields.reason).toEqual(['missing evidence'])
    expect(JSON.stringify(nodes)).not.toContain('private rejected draft')
  })

  it('opens the right evidence, follows its SQL step and links back to a different checked field', async () => {
    const { container } = show(<Harness m={withTurn(empty, answer)} />)
    await userEvent.click(screen.getByRole('button', { name: /lead time/ }))
    expect(screen.getByText('wms_db')).toBeInTheDocument()
    await userEvent.click(screen.getByText('View query', { exact: false }))
    expect(screen.getByText(/SELECT order_ref/)).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: /status · scheduled/ }))
    expect(container.querySelector('.answer-sources [aria-pressed=true]')).toHaveTextContent('scheduled')
    expect(screen.getByRole('button', { name: 'Sources' })).toHaveAttribute('aria-pressed', 'true')
    expect(container.textContent).not.toContain('SO-1 的补件已排产')
  })

  it('ties the fields of an earlier lookup to its own query', () => {
    const lookup = (field: string) => ({ outcome: 'evidence', evidence: [{ database: 'erp_db', step_index: 0, row_index: 0, field, value: 'v' }],
      evidence_payload: { steps: [{ database: 'erp_db', final_sql: `SELECT ${field} FROM orders` }] } })
    const m: ChatMessage = { ...empty, result: { ...answer, business_data: { ...lookup('signed_date'), earlier_lookups: [lookup('delivery_method')] } } }
    const { sources, steps } = evidence(m)
    const cells = sources.flatMap(s => s.cell ? [s.cell] : [])
    expect(cells.map(c => steps[c.step_index as number]?.final_sql)).toEqual(['SELECT signed_date FROM orders', 'SELECT delivery_method FROM orders'])
  })

  it('uses the actual sequence and shows safe inputs without revealing model output or raw tool responses', async () => {
    const turn_id = answer.turn_id
    const events: TurnEvent[] = [
      { turn_id, seq: 3, type: 'model_call', data: { purpose: 'rewrite', status: 'error', round: 2, output: 'private-model-metadata' }, body: { output: 'private-model-output' } },
      { turn_id, seq: 1, type: 'tool_started', data: { tool: 'knowledge_search' }, body: { args: { query: 'cabinet warranty' }, raw: 'private-raw' } },
      { turn_id: 'unrelated', seq: 2, type: 'turn_started', data: {}, body: { message: 'other-conversation' } },
    ]
    vi.mocked(api.turnEvents).mockResolvedValue({ turn_id, events })
    show(<Harness m={withTurn(empty, answer)} />)
    await userEvent.click(await screen.findByText('Start lookup'))
    expect(screen.getByText(/cabinet warranty/)).toBeVisible()
    expect(screen.getAllByText('Failed').some(el => el.className === 'xp-badge')).toBe(true)
    expect(document.body.textContent).not.toMatch(/private-model|private-raw|other-conversation/)
    await userEvent.click(screen.getByRole('button', { name: 'Retrieval' }))
    expect(screen.getByText('Follow-up lookup')).toBeVisible()
  })

  it('keeps the live timeline until the event log has been written in full', async () => {
    const turn_id = answer.turn_id
    const started: TurnEvent = { turn_id, seq: 1, type: 'tool_started', data: { tool: 'knowledge_search' }, body: {} }
    vi.mocked(api.turnEvents)
      .mockRejectedValueOnce(new ApiError(404, 'not written yet'))
      .mockResolvedValueOnce({ turn_id, events: [started] })
      .mockResolvedValue({ turn_id, events: [started, { turn_id, seq: 2, type: 'turn_completed', data: {}, body: {} }] })
    const m: ChatMessage = { ...withTurn(empty, answer),
      progress: [{ stage: 'helpdesk.retrieval', label: 'rewrite', phase: 'rewrite', round: 1, status: 'ok' }] }
    show(<Harness m={m} />)
    expect(screen.getByText('Rewrite query')).toBeVisible()
    await waitFor(() => expect(api.turnEvents).toHaveBeenCalledTimes(2), { timeout: 3_000 })
    expect(screen.queryByText('Start lookup')).toBeNull()
    expect(screen.queryByText(/Event log unavailable/)).toBeNull()
    expect(await screen.findByText('Start lookup', undefined, { timeout: 3_000 })).toBeVisible()
  })

  it('links a policy passage and shows real case versions independently from a handoff', async () => {
    vi.spyOn(caseApi, 'get').mockResolvedValue({ drafts: [{ id: 'd', version: 2, body: 'Draft for review', status: 'pending' }], events: [] } as never)
    const m: ChatMessage = { ...empty, caseId: 'c', result: { response: 'reply' },
      meta: { knowledge_sources: [{ title: 'Warranty', doc_id: 'p/01', chunk_id: 'c', excerpt: 'From delivery', score: 0.9, retrieval: 'hybrid', passage: 1 }] } }
    show(<Harness m={m} />)
    await userEvent.click(screen.getByRole('button', { name: /Warranty/ }))
    expect(screen.getByText('From delivery')).toBeInTheDocument()
    expect(screen.getByRole('link')).toHaveAttribute('href', '#/knowledge/doc/p%2F01')
    await userEvent.click(screen.getByText('Revisions'))
    expect(await screen.findByText('Draft for review')).toBeVisible()
    expect(screen.queryByText('Handoff')).toBeNull()
  })
})

const restore = (target: object, name: string) => {
  const original = Object.getOwnPropertyDescriptor(target, name)
  return () => {
    if (original) Object.defineProperty(target, name, original)
    else Reflect.deleteProperty(target, name)
  }
}
const resetDOM = ['show', 'showModal', 'close'].map(name => restore(HTMLDialogElement.prototype, name))
resetDOM.push(restore(Element.prototype, 'scrollTo'))
afterAll(() => { resetDOM.forEach(reset => reset()) })

function mockWorkspace(compact = false) {
  for (const name of ['localStorage','sessionStorage']) {
    const values = new Map()
    vi.stubGlobal(name, { getItem: (k: string) => values.get(k) ?? null, setItem: (k: string, v: string) => values.set(k,v) })
  }
  vi.stubGlobal('matchMedia', (q: string) => ({ matches: compact && q.includes('max-width'), addEventListener: vi.fn(), removeEventListener: vi.fn() }))
  // Like the browser's dialog focusing steps, show() focuses the first focusable element inside the dialog.
  HTMLDialogElement.prototype.show = function () {
    this.open = true
    this.querySelector<HTMLElement>('button, [href], input, select, textarea, [tabindex]')?.focus()
  }
  HTMLDialogElement.prototype.showModal = function () { this.open = true; this.dataset.modal = 'true' }
  HTMLDialogElement.prototype.close = function () { this.open = false }
  Element.prototype.scrollTo = vi.fn()
  vi.spyOn(api, 'health').mockResolvedValue({ status: 'ok' } as never)
  vi.spyOn(api, 'tickets').mockResolvedValue({ tickets: [], stats: {} })
  vi.spyOn(caseApi, 'list').mockResolvedValue({ tickets: [] })
}

it('keeps the selected restored turn isolated on compact screens and opens the inspector without learn mode', async () => {
  mockWorkspace(true)
  localStorage.setItem('ai-helpdesk.console.settings.v2', JSON.stringify({ conversationId: 'conv-turns' }))
  vi.spyOn(api, 'conversation').mockResolvedValue(fixtureJson('turns/conversation.json'))
  vi.spyOn(api, 'turn').mockImplementation(async (_, id) => id === answer.turn_id ? answer : handoff)
  show(<App />)
  const header = within(document.querySelector('.topbar')!)
  await userEvent.click(await header.findByRole('button', { name: 'System Explorer' }))
  const dialog = screen.getByRole('dialog', { name: 'System Explorer' })
  expect(dialog.dataset.modal).toBe('true')
  expect(await within(dialog).findByRole('button', { name: 'Handoff' })).toBeVisible()
  expect(within(dialog).queryByRole('button', { name: 'SQL' })).toBeNull()
  fireEvent.change(within(dialog).getByRole('combobox'), { target: { value: 'restored-2' } })
  await waitFor(() => expect(screen.getByRole('button', { name: 'SQL' })).toBeVisible())
  expect(screen.queryByRole('button', { name: 'Handoff' })).toBeNull()
  fireEvent(dialog, new Event('cancel'))
  expect((dialog as HTMLDialogElement).open).toBeFalsy()
  expect(screen.getByRole('button', { name: /lead time/ })).toBeVisible()
  expect(screen.queryByText(/Sources and explanations are only available/i)).toBeNull()
})

it('searches accessible documents, filters closed cases out of notifications and respects the employee role', async () => {
  mockWorkspace()
  vi.mocked(caseApi.list).mockResolvedValue({ tickets: [
    { id: 'c1', issue_type: 'wrong_item', status: 'open' },
    { id: 'c2', issue_type: 'order', status: 'resolved' },
  ] } as never)
  vi.spyOn(api, 'documents').mockResolvedValue({ documents: [{ id: 'd#1', title: 'Warranty terms' }] } as never)
  show(<App />, 'employee')
  fireEvent.keyDown(window, { key: 'k', metaKey: true })
  const search = within(screen.getByRole('dialog', { name: 'Search' }))
  expect(search.getByRole('searchbox')).toHaveFocus()
  fireEvent.change(search.getByRole('searchbox'), { target: { value: 'warranty' } })
  expect(await search.findByRole('link', { name: 'Warranty terms' })).toHaveAttribute('href', '#/knowledge/doc/d%231')
  await userEvent.click(search.getByRole('button', { name: 'Close' }))
  const bell = within(screen.getByRole('banner')).getByRole('button', { name: 'Notifications' })
  expect(bell.querySelector('.desk-unread')).toBeInTheDocument()
  await userEvent.click(bell)
  const inbox = within(screen.getByRole('dialog', { name: 'Notifications' }))
  expect(await inbox.findByRole('link', { name: /c1/ })).toHaveAttribute('href', '#/cases/c1')
  expect(inbox.queryByText('c2')).toBeNull()
  expect(bell.querySelector('.desk-unread')).toBeNull()
  expect(api.tickets).not.toHaveBeenCalled()
})

it('retains seen ticket revisions on refresh and flags a change without writing to the ticket', async () => {
  mockWorkspace()
  const ticket = fixtureJson<import('@/api/types').TicketDetail>('turns/ticket.json')
  vi.mocked(api.tickets).mockResolvedValue({ tickets: [ticket], stats: { open: 1 } })
  const change = vi.spyOn(api, 'setTicketStatus')
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const mount = () => render(<QueryClientProvider client={client}><App /></QueryClientProvider>, { lang: 'en' })
  const first = mount()
  const bell = () => screen.getByRole('button', { name: 'Notifications' })
  await waitFor(() => expect(bell().querySelector('.desk-unread')).toBeInTheDocument())
  await userEvent.click(bell())
  expect(bell()).toHaveAttribute('aria-expanded', 'true')
  await userEvent.click(screen.getByRole('button', { name: 'Close' }))
  first.unmount()
  mount()
  await waitFor(() => expect(client.isFetching()).toBe(0))
  expect(bell().querySelector('.desk-unread')).toBeNull()
  vi.mocked(api.tickets).mockResolvedValue({ tickets: [{ ...ticket, status: 'assigned', updated_at: ticket.updated_at + 1 }], stats: { assigned: 1 } })
  await client.invalidateQueries({ queryKey: ['tickets', '/api', ''] })
  await waitFor(() => expect(bell().querySelector('.desk-unread')).toBeInTheDocument())
  expect(change).not.toHaveBeenCalled()
})

it('opens workspace search from the sidebar and mobile menu, with Settings next to the account', async () => {
  mockWorkspace(true)
  show(<App />)
  await userEvent.click(screen.getByRole('button', { name: 'Search' }))
  expect(screen.getByRole('searchbox')).toHaveFocus()
  await userEvent.click(screen.getByRole('button', { name: 'Close' }))
  await userEvent.click(screen.getByRole('button', { name: 'Menu' }))
  const menu = within(screen.getByRole('dialog', { name: 'Workspace' }))
  expect(menu.getByRole('link', { name: 'Settings' })).toHaveAttribute('href', '#/settings')
  expect(menu.queryByRole('button', { name: 'Notifications' })).toBeNull()
  await userEvent.click(menu.getByRole('button', { name: 'Search' }))
  expect(screen.getByRole('searchbox')).toHaveFocus()
})

it('applies appearance and start-page preferences without exposing admin diagnostics', async () => {
  mockWorkspace()
  const path = location.pathname
  history.replaceState(null, '', '#/settings')
  try {
    show(<App />, 'employee')
    await userEvent.selectOptions(screen.getByLabelText('Appearance'), 'dark')
    expect(document.documentElement.dataset.theme).toBe('dark')
    expect(localStorage.getItem('helpdesk.theme')).toBe('dark')
    await userEvent.selectOptions(screen.getByLabelText('Start page'), 'home')
    expect(document.querySelector('a[href^="#/admin"]')).toBeNull()
    history.replaceState(null, '', path)
    fireEvent(window, new HashChangeEvent('hashchange'))
    expect(await screen.findByText('Recent conversations')).toBeVisible()
  } finally {
    history.replaceState(null, '', path)
    delete document.documentElement.dataset.theme
  }
})

it('opens on a live stream before routing, then shows the completed reply and evidence', async () => {
  mockWorkspace()
  let writer!: ReadableStreamDefaultController
  const body = new ReadableStream({ start(controller) { writer = controller } })
  vi.stubGlobal('fetch', vi.fn(async () => new Response(body)))
  const push = (event: string, data: unknown) => writer.enqueue(new TextEncoder().encode('event: ' + event + '\ndata: ' + JSON.stringify(data) + '\n\n'))
  show(<App />)
  fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Order SO-1' } })
  fireEvent.click(screen.getByRole('button', { name: 'Send' }))
  push('progress', { stage: 'helpdesk.retrieval', phase: 'rewrite', round: 1, status: 'running' })
  await userEvent.click(await screen.findByRole('button', { name: 'System Explorer' }))
  expect(await screen.findByText('Rewrite query')).toBeVisible()
  expect(api.turnEvents).not.toHaveBeenCalled()
  push('meta', answer.meta)
  push('routing', answer.routing)
  push('result', answer.result)
  writer.close()
  await waitFor(() => expect(api.turnEvents).toHaveBeenCalledWith('/api', answer.turn_id))
  expect(await screen.findByRole('button', { name: /lead time/ })).toBeVisible()
})

function autoOpenWorkspace() {
  mockWorkspace()
  const replies: ReadableStreamDefaultController[] = []
  vi.stubGlobal('fetch', vi.fn(async () => new Response(new ReadableStream({ start(reply) { replies.push(reply) } }))))
  localStorage.setItem('helpdesk.explorer.auto', 'on')
  show(<App />)
  const header = within(document.querySelector('.topbar')!)
  const explorer = () => document.querySelector<HTMLDialogElement>('dialog.inspector')!
  return {
    draft: () => screen.getByRole('textbox', { name: 'Customer question' }),
    explorer,
    closeButton: () => within(explorer()).getByRole('button', { name: 'Close inspector' }),
    toggle: () => header.getByRole('button', { name: 'System Explorer' }),
    /** Finishes the open turn with a recorded reply, then starts a new conversation. */
    newChat: async () => {
      const reply = replies.at(-1)!
      reply.enqueue(new TextEncoder().encode(fixture('en-chat-stream-order.sse')))
      reply.close()
      const button = header.getByRole('button', { name: 'New conversation' })
      await waitFor(() => expect(button).toBeEnabled())
      await userEvent.click(button)
    },
  }
}

it('leaves focus in the composer when System Explorer opens by itself on a first send', async () => {
  const w = autoOpenWorkspace()
  for (const question of ['Order SO-1', 'Order SO-2']) {
    const draft = w.draft()
    await userEvent.type(draft, question + '{Enter}')
    expect(w.explorer().open).toBe(true)
    expect(draft).toHaveFocus()
    expect(w.closeButton()).not.toHaveFocus()
    // A new conversation closes the drawer, and its first turn opens it again.
    await w.newChat()
    expect(w.explorer().open).toBe(false)
  }
})

it('moves focus into System Explorer when its top-bar button opens it, and only for that open', async () => {
  const w = autoOpenWorkspace()
  await userEvent.type(w.draft(), 'Order SO-1{Enter}')
  await userEvent.click(w.toggle())
  expect(w.explorer().open).toBe(false)
  await userEvent.click(w.toggle())
  expect(w.explorer().open).toBe(true)
  expect(w.closeButton()).toHaveFocus()
  await w.newChat()
  const draft = w.draft()
  await userEvent.type(draft, 'Order SO-2{Enter}')
  expect(w.explorer().open).toBe(true)
  expect(draft).toHaveFocus()
})
