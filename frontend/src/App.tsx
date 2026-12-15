import { lazy, Suspense, useCallback, useEffect, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { loadSettings, saveSettings, type Settings } from '@/api/client'
import { useHealth } from '@/api/hooks'
import { useT } from '@/i18n'
import type { Key } from '@/i18n/catalog'
import { useChatStream, type ChatMessage } from '@/hooks/useChatStream'
import { useTheme } from '@/hooks/useTheme'
import { DATA_TABS, href, useRoute, type DataRoute, type View } from '@/lib/route'
import type { ConnectionDraft } from '@/components/AdminPanel'
import { ChatPanel, ScopeGuide } from '@/components/ChatPanel'
import { RoutingInspector } from '@/components/RoutingInspector'
import { Sidebar, Home, Preferences, DeskPopup, NotificationBell, type Popup, type Recent } from '@/components/Sidebar'
import { TicketsPanel } from '@/components/TicketsPanel'
import { InspectorDrawer } from '@/components/InspectorDrawer'
import { Icon } from '@/components/Icon'
import { useRestoredTurn } from '@/hooks/useRestoredTurn'
import { SystemExplorer } from '@/components/SystemExplorer'
import { evidence, type Selection } from '@/lib/explorer'
import { usePermissions } from '@/auth/session'

// Keep diagnostics, document management and the data browser out of the initial conversation bundle.
const AdminPanel = lazy(() => import('@/components/AdminPanel').then(m => ({ default: m.AdminPanel })))
const KnowledgePanel = lazy(() => import('@/components/KnowledgePanel').then(m => ({ default: m.KnowledgePanel })))
const DataPanel = lazy(() => import('@/components/data/DataPanel').then((m) => ({ default: m.DataPanel })))
const loadingPage = <div className="page"><div className="page-inner"><p className="empty" role="status">…</p></div></div>

const TITLE_KEYS: Record<View, Key> = {
  home: 'nav.home',
  settings: 'nav.settings',
  chat: 'nav.chat',
  knowledge: 'nav.knowledge',
  tickets: 'nav.tickets',
  data: 'nav.data',
  admin: 'nav.admin',
}

const INSPECTOR_KEY = 'helpdesk.explorer.auto'
const RECENT_KEY = 'helpdesk.recent'
const EXPLAIN_KEY = 'helpdesk.explain'
const STREAM_KEY = 'helpdesk.stream'

function loadRecent(): Recent[] {
  try {
    const saved = JSON.parse(sessionStorage.getItem(RECENT_KEY) || '[]')
    return Array.isArray(saved) ? saved.filter(r => typeof r?.id === 'string' && typeof r.title === 'string') : []
  } catch { return [] }
}

export default function App() {
  const permissions = usePermissions()
  const [settings, setSettings] = useState<Settings>(loadSettings)
  const [streaming, setStreaming] = useState(() => localStorage.getItem(STREAM_KEY) !== 'off')
  // 学习模式：默认关。打开后每轮讲一遍实际发生了什么，并能打开编排检查器。
  const [explain, setExplain] = useState(() => localStorage.getItem(EXPLAIN_KEY) === 'on')
  const [chatGeneration, setChatGeneration] = useState(0)
  const [pinned, setPinned] = useState<string | null>(null)
  const { theme, toggle, appearance, setAppearance } = useTheme()
  const [popup, setPopup] = useState<Popup | null>(null)
  const [recent, setRecent] = useState<Recent[]>(loadRecent)
  const [selection, select] = useState<Selection>({ section: 'Trace' })
  const { t, lang } = useT()
  const en = lang === 'en'
  const { route, navigate } = useRoute()
  const queryClient = useQueryClient()

  // 编排阈值和"这个实例接了什么"都在 /health 里；侧栏本来就在轮询它，这里读的是同一份缓存。
  // 取不到就不传：前端不写死后端常量，宁可少讲一个数字。
  const health = useHealth(settings.apiBaseUrl).data
  const routingConfig = health?.routing
  const thresholds = routingConfig
    ? { minScore: routingConfig.supporting_min_score, minRatio: routingConfig.supporting_min_ratio }
    : undefined

  const [auto, setAuto] = useState(() => localStorage.getItem(INSPECTOR_KEY) === 'on')
  const [inspectorOpen, setInspector] = useState(auto)
  // True from openInspector() until the drawer is open. The drawer also opens by itself (auto-open as the first
  // turn appears, coming back to the chat page), and then focus stays where it was, normally in the composer.
  const [focusOnOpen, setFocusOnOpen] = useState(false)
  const resetTurn = useCallback(() => { setPinned(null); select({ section: 'Trace' }) }, [])

  const updateSettings = useCallback((patch: Partial<Settings>) => {
    setSettings((prev) => {
      const next = { ...prev, ...patch }
      saveSettings(next)
      return next
    })
  }, [])

  const onConversationId = useCallback((id: string) => {
    setSettings((prev) => {
      if (prev.conversationId || !id) return prev
      const next = { ...prev, conversationId: id }
      saveSettings(next)
      return next
    })
  }, [])

  // 服务端已不认这个 conv_id（404）：清掉，别让下一条消息顶着一个假的历史 id 发出去
  const onConversationLost = useCallback(() => updateSettings({ conversationId: '' }), [updateSettings])
  const onCaseId = useCallback((caseId: string) => updateSettings({ caseId }), [updateSettings])

  const { messages, busy, restoring, send, clear } =
    useChatStream(settings, onConversationId, onConversationLost, onCaseId, permissions.operations)

  // 这一轮建了工单：侧栏的待处理数和工单列表马上重新取，不等下一次轮询
  const latestTicket = [...messages].reverse().find((m) => m.result?.ticket_id)?.result?.ticket_id
  useEffect(() => {
    if (!latestTicket) return
    void queryClient.invalidateQueries({ queryKey: ['health'] })
    void queryClient.invalidateQueries({ queryKey: ['tickets'] })
  }, [latestTicket, queryClient])

  // 「新建对话」要连 conv_id 一起清。只清屏幕不清 id，服务端记忆还在，
  // 下一条消息接着上一个会话答——操作员以为是新客户，模型不这么认为。
  const startNewChat = useCallback(() => {
    clear()
    setChatGeneration((generation) => generation + 1)
    resetTurn()
    setInspector(auto)
    updateSettings({ conversationId: '', caseId: '' })
    navigate(href.chat())
  }, [clear, updateSettings, navigate, auto, resetTurn])

  const saveConnection = useCallback((draft: ConnectionDraft) => {
    setStreaming(draft.streaming)
    localStorage.setItem(STREAM_KEY, draft.streaming ? 'on' : 'off')
    // 换了会话 id：先清屏，恢复历史的那个 effect 只在屏幕上没有消息时才拉
    if (draft.conversationId.trim() !== settings.conversationId) {
      clear()
      resetTurn()
      setChatGeneration((generation) => generation + 1)
    }
    updateSettings({
      apiBaseUrl: draft.apiBaseUrl.trim() || settings.apiBaseUrl,
      userId: draft.userId.trim() || settings.userId,
      conversationId: draft.conversationId.trim(),
    })
    // 钥匙或地址变了，之前取到的（或没取到的）数据都不算数了
    void queryClient.invalidateQueries()
  }, [clear, resetTurn, queryClient, settings.apiBaseUrl, settings.conversationId, settings.userId, updateSettings])

  const view = route.view
  const isChat = view === 'chat'
  const title = messages.find(m => m.role === 'user')?.content.trim().slice(0, 72)
  const turns = messages.flatMap((m, i) => m.role === 'assistant' ? [
    { message: m, question: messages[i - 1]?.role === 'user' ? messages[i - 1]?.content : undefined },
  ] : [])
  const current = turns.find(x => x.message.id === pinned) ?? turns.at(-1)
  const inspected = current?.message
  const drawerOpen = !!inspected && isChat && inspectorOpen
  const restored = useRestoredTurn(settings.apiBaseUrl, inspected ?? { id: '', role: 'assistant', content: '' },
    drawerOpen && !!inspected?.restored)
  const resolved = restored.state === 'ready' ? restored.message : inspected
  // The user asked for the drawer (top-bar toggle, inspect(), a shortcut): it opens and takes focus.
  const openInspector = () => { setFocusOnOpen(true); setInspector(true) }
  useEffect(() => { if (drawerOpen && focusOnOpen) setFocusOnOpen(false) }, [drawerOpen, focusOnOpen])
  const inspect = (m: ChatMessage, target: Selection = { section: 'Trace' }) => {
    setPinned(m.id)
    select(target)
    openInspector()
  }

  useEffect(() => {
    const id = settings.conversationId
    if (!id || !title || restoring) return
    setRecent(prev => [{ id, caseId: settings.caseId, title }, ...prev.filter(r => r.id !== id)].slice(0, 20))
  }, [settings.conversationId, settings.caseId, title, restoring])
  useEffect(() => {
    try { sessionStorage.setItem(RECENT_KEY, JSON.stringify(recent)) } catch { /* memory only */ }
  }, [recent])
  const recents = { recent, busy: busy || restoring, resume: (r: Recent) => {
    if (busy || restoring) return
    setPopup(null)
    if (settings.conversationId !== r.id || settings.caseId !== r.caseId) {
      clear()
      resetTurn()
      setInspector(auto)
      setChatGeneration(n => n + 1)
      updateSettings({ conversationId: r.id, caseId: r.caseId || '' })
    }
    navigate(href.chat())
  } }

  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.isComposing || document.querySelector('dialog[open]:not(.inspector), dialog[open][aria-modal=true]')) return
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault()
        setPopup('search')
      } else if (e.key === 'Escape' && drawerOpen) setInspector(false)
    }
    window.addEventListener('keydown', key)
    return () => window.removeEventListener('keydown', key)
  }, [drawerOpen])

  // 数据页切走时只隐藏不卸载：问数页上可能有一个问题正在跑（几十秒），去看一眼工单再回来不能丢。
  // 没进过数据页之前不挂载，免得一打开工作台就去请求 SQL Agent。
  const [dataRoute, setDataRoute] = useState<DataRoute | null>(route.view === 'data' ? route : null)
  useEffect(() => { if (route.view === 'data') setDataRoute(route) }, [route])
  const inspector = <RoutingInspector message={inspected} thresholds={thresholds} base={settings.apiBaseUrl} />
  const sub = route.view === 'tickets' ? route.ticketId : route.view === 'knowledge' ? route.docId : undefined
  const context = resolved && !isChat ? evidence(resolved) : undefined
  const source = route.view === 'knowledge' && route.docId
    ? context?.sources.find(s => s.doc?.doc_id === route.docId) : undefined
  const backTo: Selection | undefined = source ? { section: 'Sources', source: source.id }
    : route.view === 'data' && route.page === 'run' && context?.data?.run_id === route.runId
      ? { section: 'SQL', source: selection.source }
    : route.view === 'tickets' && route.ticketId && route.ticketId === (context?.caseId || resolved?.result?.ticket_id || resolved?.ticketId)
      ? { section: context?.caseId && !resolved?.result?.handoff ? 'Revisions' : 'Handoff' } : undefined
  return (
    <div className="app desk" data-inspector={drawerOpen ? 'open' : 'closed'}>
      <Sidebar base={settings.apiBaseUrl} view={view} open={setPopup} />
      {popup && <DeskPopup mode={popup} key={popup} base={settings.apiBaseUrl} view={view} open={setPopup} {...recents} />}
      <main className="main">
        <header className="topbar">
          <button className="icon-btn desk-hamburger" aria-label={en ? 'Menu' : '菜单'} onClick={() => setPopup('menu')}><Icon name="menu" /></button>
          <h1>{isChat ? <button className="desk-current" onClick={() => setPopup('recent')} aria-haspopup="dialog">
            <span>{title || t('shell.newChat')}</span><Icon name="down" size={14} />
          </button> : sub ? <a href={view === 'knowledge' ? href.knowledge() : href.tickets()} className="desk-current">
            {t(TITLE_KEYS[view])}<Icon name="right" size={14} /><span>{sub}</span></a> : t(TITLE_KEYS[view])}</h1>
          <span className="spacer" />
          {backTo && inspected && <button className="desk-toggle" aria-label="System Explorer" onClick={() => {
            inspect(inspected, backTo)
            navigate(href.chat())
          }}><Icon name="nodes" size={16} /><span>System Explorer</span></button>}
          {route.view === 'data' && <div className="tabs" role="tablist" aria-label={t('sq.tabs')}>
            {DATA_TABS.map(id => {
              const active = (route.page === 'run' ? 'history' : route.page) === id
              return <a key={id} role="tab" aria-selected={active} className={active ? 'tab is-active' : 'tab'}
                href={id === 'ask' ? href.dataAsk() : id === 'explore' ? href.dataExplore() : href.dataHistory()}>
                {t(`sq.tab.${id}`)}
              </a>
            })}
          </div>}
          {(isChat || view === 'home') && <button className={isChat ? 'icon-btn' : 'btn btn-primary'} onClick={startNewChat}
            disabled={busy || restoring} aria-label={t('shell.newChat')} title={t('shell.newChat')}>
            <Icon name={isChat ? 'edit' : 'plus'} />{!isChat && t('shell.newChat')}
          </button>}
          {isChat && inspected && <button className="desk-toggle" aria-label="System Explorer" aria-pressed={drawerOpen}
            onClick={() => { if (drawerOpen) setInspector(false); else { resetTurn(); openInspector() } }}>
            <Icon name="nodes" size={16} /><span>System Explorer</span>
          </button>}
          <NotificationBell base={settings.apiBaseUrl} expanded={popup === 'notifications'} open={setPopup} />
        </header>
        {view === 'home' && <Home base={settings.apiBaseUrl} {...recents} />}
        {view === 'settings' && <Preferences appearance={appearance} change={setAppearance} auto={auto} setAuto={next => {
          setAuto(next); setInspector(next); localStorage.setItem(INSPECTOR_KEY, next ? 'on' : 'off')
        }}>
          <label>{t('cw.learn')}<input type="checkbox" role="switch" checked={explain} onChange={e => {
            setExplain(e.target.checked); localStorage.setItem(EXPLAIN_KEY, e.target.checked ? 'on' : 'off')
          }} /></label>
          <details><summary>{t('cw.scope.open')}</summary><ScopeGuide capabilities={health?.capabilities} /></details>
        </Preferences>}
        {/* 对话面板切走时只隐藏不卸载：回复还在流的时候去查一眼知识库，回来不能丢 */}
        <div className="chat-view" hidden={!isChat}>
          <ChatPanel key={chatGeneration}
            messages={messages} busy={busy} explain={explain} restoring={restoring}
            capabilities={health?.capabilities} routingConfig={routingConfig} base={settings.apiBaseUrl}
            caseId={settings.caseId} onCaseChange={caseId => { clear(); resetTurn(); updateSettings({ caseId, conversationId: '' }) }}
            onSend={(text, materials) => { resetTurn(); return send(text, streaming, materials) }}
            onInspect={inspect} inspected={drawerOpen ? resolved : undefined}
            activeSource={drawerOpen && resolved && ['Sources', 'SQL'].includes(selection.section)
              ? selection.source ?? evidence(resolved).sources[0]?.id : undefined}
          />
        </div>
        {route.view === 'knowledge' && <Suspense fallback={loadingPage}>
          <KnowledgePanel base={settings.apiBaseUrl} mode={route.mode} docId={route.docId}
                          category={route.category} navigate={navigate} />
        </Suspense>}
        {route.view === 'tickets' && <TicketsPanel key={String(route.isCase) + route.ticketId} isCase={route.isCase} base={settings.apiBaseUrl} ticketId={route.ticketId} />}
        {dataRoute && (
          <div className="data-view" hidden={view !== 'data'}>
            <Suspense fallback={loadingPage}>
              <DataPanel route={dataRoute} />
            </Suspense>
          </div>
        )}
        {route.view === 'admin' && !permissions.admin && <p role="alert">{en ? 'Administrator access required.' : '此页面需要管理员权限。'}</p>}
        {route.view === 'admin' && permissions.admin && <Suspense fallback={loadingPage}>
          <AdminPanel base={settings.apiBaseUrl} tab={route.tab} settings={settings} streaming={streaming}
                      onSave={saveConnection} inspector={inspector} theme={theme} onToggleTheme={toggle} />
        </Suspense>}
      </main>

      <InspectorDrawer open={drawerOpen} focusOnOpen={focusOnOpen} onClose={() => setInspector(false)}>
        {drawerOpen && resolved && <SystemExplorer key={resolved.id} message={resolved} question={current?.question}
          base={settings.apiBaseUrl} selection={selection} select={select} restored={inspected?.restored ? restored : undefined}
          switcher={<select className="xp-switcher" aria-label={en ? 'Conversation turn' : '对话轮次'} value={resolved.id}
            onChange={e => { setPinned(e.target.value); select({ section: 'Trace' }) }}>
            {turns.map(({ message, question }, i) => <option key={message.id} value={message.id}>
              {i + 1} · {(question || message.content || t('nav.chat')).slice(0, 90)}
            </option>)}
          </select>} />}
      </InspectorDrawer>
    </div>
  )
}
