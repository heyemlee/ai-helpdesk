import type {
  PolicyMetadata, PolicyScope, Attachment, CaseAction, CaseDetail, CaseInput, CaseReceipt, CaseSummary,
  ChatConnectionBody, ChatModelBody, ChatRequest, ChatResponse, ConversationResponse,
  EmbeddingConnectionBody, EmbeddingModelBody, EvalReport, HealthResponse, ImportResult,
  KnowledgeCategoryOverview, KnowledgeDocument, KnowledgeDocumentDetail, KnowledgeDocumentList,
  ModelListResult, ModelStatus, ModelTestResult, MonitorSummary, SearchResponse, SopList, StreamEvent,
  TicketDetail, TicketList, TurnEvent, TurnProjection,
} from './types'

const DEFAULT_API_BASE = import.meta.env.VITE_API_BASE_URL || '/api'
const STORAGE_KEY = 'ai-helpdesk.console.settings.v2'


export interface Settings {
  caseId?: string
  userId: string
  conversationId: string
  apiBaseUrl: string
}

export function loadSettings(): Settings {
  try {
    const saved = JSON.parse(localStorage.getItem(STORAGE_KEY) || '{}') as Partial<Settings>
    return {
      userId: saved.userId || 'u1001',
      conversationId: saved.conversationId || '',
      apiBaseUrl: DEFAULT_API_BASE,
      ...(saved.caseId ? { caseId: saved.caseId } : {}),
    }
  } catch {
    return { userId: 'u1001', conversationId: '', apiBaseUrl: DEFAULT_API_BASE }
  }
}

export function saveSettings(settings: Settings): void {
  localStorage.setItem(STORAGE_KEY, JSON.stringify(settings))
}

// Session secret remains in an HttpOnly cookie. Only the CSRF value is in memory.
let csrfToken = ''
let sessionIdentity = ''
let identityGeneration = 0
export const sessionStamp = () => identityGeneration
export const setSessionIdentity = (value: string) => { if (sessionIdentity !== value) identityGeneration++; sessionIdentity = value }
export const setCsrfToken = (value: string) => { csrfToken = value }
export const authHeaders = (): Record<string, string> => ({ ...(csrfToken ? { 'X-CSRF-Token': csrfToken } : {}), ...(sessionIdentity ? { 'X-Employee-Session': sessionIdentity } : {}) })
export function sessionExpired(status: number, stamp: number) {
  if (status === 401 && stamp === identityGeneration) window.dispatchEvent(new Event('employee-session-expired'))
}

const trimSlash = (v: string) => v.replace(/\/+$/, '')

export class ApiError extends Error {
  /** 后端错误体里 `detail` 的原样内容。模型连接的接口在这里给出 `{code, message, test}`。 */
  constructor(readonly status: number, message: string, readonly detail?: unknown) {
    super(message)
    this.name = 'ApiError'
  }
}

/**
 * 拼错误文案。detail 为空体、null 或 undefined 时不要再拼冒号——
 * 否则界面上会出现 "500 Internal Server Error: null" 或结尾一个孤立冒号。
 */
function errorMessage(status: number, statusText: string, detail: unknown): string {
  // FastAPI 的错误体是 {"detail": "..."}：把那句话取出来，别把 JSON 外壳也显示给人看
  const inner = detail && typeof detail === 'object' && 'detail' in detail
    ? (detail as { detail: unknown }).detail
    : detail
  const text =
    typeof inner === 'string' ? inner
      : inner === null || inner === undefined ? ''
        : JSON.stringify(inner)
  const head = `${status} ${statusText}`.trim()
  const body = text.trim()
  return body ? `${head}: ${body}` : head
}

async function request<T>(base: string, path: string, init?: RequestInit): Promise<T> {
  const stamp = sessionStamp()
  const response = await fetch(`${trimSlash(base)}${path}`, {
    ...init,
    credentials: 'same-origin',
    headers: { ...authHeaders(), ...(init?.headers as Record<string, string> | undefined) },
  })
  const text = await response.text()
  let data: unknown = null
  try {
    data = text ? JSON.parse(text) : null
  } catch {
    data = text
  }
  if (!response.ok) {
    sessionExpired(response.status, stamp)
    const detail = data && typeof data === 'object' && 'detail' in data
      ? (data as { detail: unknown }).detail
      : undefined
    throw new ApiError(response.status, errorMessage(response.status, response.statusText, data), detail)
  }
  return data as T
}

const json = (body: unknown, method = 'POST'): RequestInit => ({
  method,
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(body),
})

export const api = {
  newConversation: (base: string) => request<{ conv_id: string }>(base, '/auth/conversations', json({})),
  health: (base: string) => request<HealthResponse>(base, '/health'),
  monitor: (base: string) => request<MonitorSummary>(base, '/monitor'),

  search: (base: string, query: string, topK = 5, scope?: PolicyScope) =>
    request<SearchResponse>(base, '/search', json({ query, top_k: topK, policy_scope: scope ?? {} })),

  chat: (base: string, body: ChatRequest) =>
    request<ChatResponse>(base, '/chat', json(body)),

  conversation: (base: string, convId: string) =>
    request<ConversationResponse>(base, `/conversations/${encodeURIComponent(convId)}`),
  /** 一轮的经过。404：超出保留期，或者当时事件日志没开 */
  turnEvents: (base: string, turnId: string) =>
    request<{ turn_id: string; events: TurnEvent[] }>(base, `/turns/${encodeURIComponent(turnId)}/events`),
  turn: (base: string, turnId: string) =>
    request<TurnProjection>(base, `/turns/${encodeURIComponent(turnId)}`),

  runEval: (base: string) => request<EvalReport>(base, '/eval/run', json({})),

  documents: (base: string, query = '', category = '') =>
    request<KnowledgeDocumentList>(
      base,
      `/knowledge/documents?limit=200${query ? `&q=${encodeURIComponent(query)}` : ''}`
        + (category ? `&category=${encodeURIComponent(category)}` : ''),
    ),

  document: (base: string, docId: string) =>
    request<KnowledgeDocumentDetail>(base, `/knowledge/documents/${encodeURIComponent(docId)}`),

  categories: (base: string) => request<KnowledgeCategoryOverview>(base, '/knowledge/categories'),

  /** 只改分类：正文、片段和检索都不受影响。空串是未分类。 */
  setDocumentPolicy: (base: string, docId: string, policy: PolicyMetadata, expected_revision: string) =>
    request<KnowledgeDocumentDetail>(base, `/knowledge/documents/${encodeURIComponent(docId)}`, json({ policy, expected_revision }, 'PATCH')),

  setDocumentCategory: (base: string, docId: string, category: string) =>
    request<KnowledgeDocument>(
      base, `/knowledge/documents/${encodeURIComponent(docId)}`, json({ category }, 'PATCH'),
    ),

  addKnowledge: (base: string, documents: Array<{ title: string; content: string; category?: string; policy?: PolicyMetadata }>) =>
    request<ImportResult>(base, '/knowledge/add', json({ documents })),

  /** category 是这次导入的分类；JSON 文件里每篇自己写了 category 的以它为准。 */
  uploadKnowledge: (base: string, file: File, category = '', policy?: PolicyMetadata) => {
    const form = new FormData()
    form.append('file', file)
    if (policy) form.append('policy', JSON.stringify(policy))
    if (category) form.append('category', category)
    return request<ImportResult>(base, '/knowledge/upload', { method: 'POST', body: form })
  },

  sops: (base: string) => request<SopList>(base, '/sops'),

  tickets: (base: string, status = '') =>
    request<TicketList>(base, `/tickets?limit=200${status ? `&status=${encodeURIComponent(status)}` : ''}`),

  ticket: (base: string, ticketId: string) =>
    request<TicketDetail>(base, `/tickets/${encodeURIComponent(ticketId)}`),

  setTicketStatus: (base: string, ticketId: string, status: string) =>
    request<TicketDetail>(base, `/tickets/${encodeURIComponent(ticketId)}/status`, json({ status })),

  // ── 模型连接（管理与诊断 → 模型连接）。Key 只往里送，响应里永远没有它 ──
  modelStatus: (base: string) => request<ModelStatus>(base, '/admin/model'),
  listChatModels: (base: string, body: ChatConnectionBody) =>
    request<ModelListResult>(base, '/admin/model/chat/models', json(body)),
  listEmbeddingModels: (base: string, body: EmbeddingConnectionBody) =>
    request<ModelListResult>(base, '/admin/model/embedding/models', json(body)),
  testChatModel: (base: string, body: ChatModelBody) =>
    request<ModelTestResult>(base, '/admin/model/chat/test', json(body)),
  saveChatModel: (base: string, body: ChatModelBody & { force?: boolean }) =>
    request<ModelStatus & { test: ModelTestResult }>(base, '/admin/model/chat', json(body, 'PUT')),
  clearChatModel: (base: string) =>
    request<ModelStatus>(base, '/admin/model/chat', { method: 'DELETE' }),
  testEmbeddingModel: (base: string, body: EmbeddingModelBody) =>
    request<ModelTestResult>(base, '/admin/model/embedding/test', json(body)),
  saveEmbeddingModel: (base: string, body: EmbeddingModelBody) =>
    request<ModelStatus & { test: ModelTestResult }>(base, '/admin/model/embedding', json(body, 'PUT')),
  clearEmbeddingModel: (base: string) =>
    request<ModelStatus>(base, '/admin/model/embedding', { method: 'DELETE' }),
}

/**
 * 多久什么都没收到（连心跳注释都没有）就当这条连接已经死了。服务端静默满 15 秒发一条
 * `: ping`，所以正常的流不会这么久没动静。
 *
 * 为什么要它：连接可能"半开"——API 实例被杀掉、容器重启时，前面的代理或者 Docker 的端口
 * 转发不一定会把连接关掉，浏览器这一头就一直挂着等。实测过：Vite 的代理加 Docker Desktop，
 * API 重启之后请求一直停在 pending，一个字节都不再来，也不报错。
 */
export const STREAM_IDLE_MS = 45_000

/** 连接静默超过 STREAM_IDLE_MS：当作断线处理（排队模式下按 run_id 续流） */
export class StreamIdle extends Error {
  constructor(ms: number) {
    super(`${Math.round(ms / 1000)} 秒没有收到任何数据，连接可能已经断开`)
    this.name = 'StreamIdle'
  }
}

/**
 * 消费 /chat/stream 的 SSE。
 *
 * 浏览器原生的 EventSource 只支持 GET，而这个接口是 POST，
 * 所以用 fetch + ReadableStream 手动按 SSE 线格式解析。
 *
 * idempotencyKey 随请求发出（Idempotency-Key）：后端在排队模式下按它去重，同一个键
 * 重复提交拿到的是同一个 run。inline 模式的后端不认它，也不受影响。
 */
export async function* streamChat(
  base: string,
  body: ChatRequest,
  signal?: AbortSignal,
  idempotencyKey?: string,
  idleMs: number = STREAM_IDLE_MS,
): AsyncGenerator<StreamEvent> {
  const stamp = sessionStamp()
  const response = await fetch(`${trimSlash(base)}/chat/stream`, {
    method: 'POST',
    credentials: 'same-origin',
    headers: {
      'Content-Type': 'application/json',
      ...(idempotencyKey ? { 'Idempotency-Key': idempotencyKey } : {}),
      ...authHeaders(),
    },
    body: JSON.stringify(body),
    signal: signal ?? null,
  })
  sessionExpired(response.status, stamp)
  yield* readSse(response, idleMs)
}

/**
 * 断线之后接着读一个 run 的帧流（排队模式，GET /runs/{run_id}/events）。
 *
 * 带上最后收到的那一帧的 id（Last-Event-ID），后端从它后面接着发：一帧不重、一帧不漏。
 * 没收到过任何带 id 的帧时从头读。
 */
export async function* streamRun(
  base: string,
  runId: string,
  lastEventId?: string,
  signal?: AbortSignal,
  idleMs: number = STREAM_IDLE_MS,
): AsyncGenerator<StreamEvent> {
  const stamp = sessionStamp()
  const response = await fetch(`${trimSlash(base)}/runs/${encodeURIComponent(runId)}/events`, {
    headers: { ...(lastEventId ? { 'Last-Event-ID': lastEventId } : {}), ...authHeaders() },
    signal: signal ?? null,
  })
  sessionExpired(response.status, stamp)
  yield* readSse(response, idleMs)
}

/** 等 promise，idleMs 之内没结果就先调 onIdle（关掉读取器），再抛 StreamIdle */
function withinIdle<T>(promise: Promise<T>, idleMs: number, onIdle: () => void): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const timer = setTimeout(() => {
      onIdle()
      reject(new StreamIdle(idleMs))
    }, idleMs)
    promise.then(
      (value) => { clearTimeout(timer); resolve(value) },
      (error: unknown) => { clearTimeout(timer); reject(error) },
    )
  })
}

async function* readSse(response: Response, idleMs: number = STREAM_IDLE_MS): AsyncGenerator<StreamEvent> {
  if (!response.ok || !response.body) {
    const raw = await response.text()
    let detail: unknown = raw
    try { detail = raw ? JSON.parse(raw) : null } catch { /* 不是 JSON 就按原文显示 */ }
    throw new ApiError(response.status, errorMessage(response.status, response.statusText, detail))
  }

  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''

  try {
    for (;;) {
      const { done, value } = await withinIdle(reader.read(), idleMs, () => { void reader.cancel().catch(() => {}) })
      if (done) break
      buffer += decoder.decode(value, { stream: true })

      // SSE 用空行分隔事件；最后一段可能被截断，留在 buffer 里等下一片
      const blocks = buffer.split('\n\n')
      buffer = blocks.pop() ?? ''
      for (const block of blocks) {
        const parsed = parseSseBlock(block)
        if (parsed) yield parsed
      }
    }
    const tail = parseSseBlock(buffer)
    if (tail) yield tail
  } finally {
    try { reader.releaseLock() } catch { /* 读取器已经取消或者正被占着：不用再放 */ }
  }
}

export function parseSseBlock(block: string): StreamEvent | null {
  let event = ''
  let id = ''
  const dataLines: string[] = []
  for (const line of block.split('\n')) {
    if (line.startsWith('event:')) event = line.slice(6).trim()
    else if (line.startsWith('data:')) dataLines.push(line.slice(5).trim())
    else if (line.startsWith('id:')) id = line.slice(3).trim()
  }
  if (!event || dataLines.length === 0) return null
  try {
    const data = JSON.parse(dataLines.join('\n'))
    return (id ? { event, data, id } : { event, data }) as StreamEvent
  } catch {
    return null
  }
}

export const caseApi = {
  list: (base: string) => request<{ tickets: CaseSummary[] }>(base, '/tickets/cases'),
  get: (base: string, id: string) => request<CaseDetail>(base, `/tickets/${encodeURIComponent(id)}/case`),
  input: (base: string, body: CaseInput) => request<CaseReceipt>(base, '/tickets/cases/inputs', json(body)),
  act: (base: string, id: string, body: CaseAction) =>
    request<CaseDetail>(base, `/tickets/${encodeURIComponent(id)}/case/actions`, json(body)),
  approve: (base: string, c: CaseDetail, draft: CaseDetail['drafts'][number]) =>
    request<CaseDetail>(base, `/tickets/${encodeURIComponent(c.id)}/case/drafts/${encodeURIComponent(draft.id)}/approve`,
      json({ expected_version: c.version, expected_control_version: c.control_version, body_hash: draft.body_hash })),
  adopt: (base: string, id: string, updated: number, reason: string) =>
    request<CaseDetail>(base, `/tickets/${encodeURIComponent(id)}/case/adopt`,
      json({ expected_ticket_updated_at: updated, reason })),
}

export const attachmentApi = {
  upload: (base: string, file: File, key: string) => {
    const body = new FormData(); body.append('file', file)
    return request<Attachment>(base, '/attachments', { method: 'POST', body, headers: { 'Idempotency-Key': key } })
  },
  remove: (base: string, id: string) => request<void>(base, `/attachments/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  content: async (base: string, id: string, preview = false): Promise<Blob> => {
    const stamp = sessionStamp()
    const res = await fetch(`${trimSlash(base)}/attachments/${encodeURIComponent(id)}/content?preview=${preview}`, { headers: authHeaders() })
    if (!res.ok) sessionExpired(res.status, stamp)
    if (!res.ok) throw new ApiError(res.status, 'Attachment access failed')
    return res.blob()
  },
}
