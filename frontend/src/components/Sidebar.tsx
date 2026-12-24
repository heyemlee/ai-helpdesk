import { useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { LogoutContext, useEmployee, usePermissions } from '@/auth/session'
import { api, caseApi } from '@/api/client'
import { useHealth } from '@/api/hooks'
import { useT } from '@/i18n'
import { Icon } from './Icon'
import { href, type View } from '@/lib/route'
import type { Appearance } from '@/hooks/useTheme'
import { StatusChip } from './TicketsPanel'

const pages = [
  ['home', 'home', href.home()], ['chat', 'chat', href.chat()], ['knowledge', 'book', href.knowledge()],
  ['tickets', 'ticket', href.tickets()], ['data', 'db', href.dataAsk()],
] as const

export type Popup = 'search' | 'notifications' | 'recent' | 'profile' | 'menu'
export type Recent = { id: string; caseId?: string; title: string }
type Open = (p: Popup | null) => void

function Navigation({ base, view, open, close }: { base: string; view: View; open: Open; close?: () => void }) {
  const { t, lang } = useT()
  const en = lang === 'en'
  const actor = useEmployee()
  const health = useHealth(base)
  const count = health.data?.tickets?.open
  const status = health.isError ? 'down' : health.data?.status === 'ok' ? 'ok' : 'connecting'
  return <>
    <div className="desk-brand">
      <button onClick={() => open('search')} aria-label="AI Helpdesk" aria-haspopup="dialog">
        <span className="desk-mark"><Icon name="headset" size={19} /></span><span>AI Helpdesk</span><Icon name="down" size={14} />
      </button>
      {close && <button onClick={close} aria-label={en ? 'Close' : '关闭'}><Icon name="close" /></button>}
    </div>
    <div className="desk-links desk-search">
      <button onClick={() => open('search')} title={en ? 'Search' : '搜索'} aria-label={en ? 'Search' : '搜索'}
        aria-haspopup="dialog" aria-keyshortcuts="Meta+K Control+K">
        <Icon name="search" /><span>{en ? 'Search…' : '搜索…'}</span><kbd>{/Mac/i.test(navigator.platform) ? '⌘ K' : 'Ctrl K'}</kbd>
      </button>
    </div>
    <div className="desk-links">
      <nav aria-label={t('nav.section.workbench')}>{pages.map(([id, icon, to]) =>
        <a key={id} onClick={close} href={to} title={t(`nav.${id}`)} aria-label={t(`nav.${id}`)} aria-current={view === id ? 'page' : undefined}>
          <Icon name={icon} /><span>{t(`nav.${id}`)}</span>
          {id === 'tickets' && !!count && <small title={t('nav.tickets.open', { n: count })}>{count}</small>}
        </a>)}</nav>
    </div>
    <div className="desk-links desk-footer">
      <a onClick={close} href={href.settings()} title={t('nav.settings')} aria-label={t('nav.settings')}
        aria-current={view === 'settings' ? 'page' : undefined}>
        <Icon name="settings" /><span>{t('nav.settings')}</span>
      </a>
    </div>
    <button className="desk-person" onClick={() => open('profile')} aria-haspopup="dialog" title={actor?.actor_id}>
      <span className="desk-avatar">{actor?.actor_id.slice(0, 2).toUpperCase()}</span>
      <span>{actor?.actor_id}</span><span className="sr-only">{t(`shell.status.${status}`)}</span><b>···</b>
    </button>
  </>
}

export function Sidebar({ base, view, open }: { base: string; view: View; open: Open }) {
  const [fold, setFold] = useState(() => globalThis.localStorage?.getItem('helpdesk.fold') === 'true')
  const en = useT().lang === 'en'
  return <aside className="desk-rail" data-fold={fold}>
    <Navigation base={base} view={view} open={open} />
    <button className="desk-fold" aria-label={fold ? en ? 'Expand sidebar' : '展开侧栏' : en ? 'Collapse sidebar' : '收起侧栏'}
      onClick={() => { globalThis.localStorage?.setItem('helpdesk.fold', String(!fold)); setFold(!fold) }}><Icon name="right" size={14} /></button>
  </aside>
}

function useInbox(base: string, poll = false) {
  const { operations } = usePermissions()
  const refresh = { retry: false, refetchInterval: poll ? 20_000 : 0 }
  const tickets = useQuery({ queryKey: ['tickets', base, ''], queryFn: () => api.tickets(base, ''), enabled: operations, ...refresh })
  const cases = useQuery({ queryKey: ['tickets', base, 'cases'], queryFn: () => caseApi.list(base), ...refresh })
  const { items, pending } = useMemo(() => {
    const ids = new Set(cases.data?.tickets.map(c => c.id))
    const items = [
      ...(cases.data?.tickets ?? []).map(c => ({
        id: c.id, title: c.order_refs?.join(', ') || c.issue_type.replaceAll('_', ' '), status: c.status,
        to: href.case(c.id), revision: [c.version, c.control_version],
      })),
      ...(operations ? tickets.data?.tickets ?? [] : []).filter(t => !ids.has(t.id)).map(t => ({
        id: t.id, title: t.last_message || t.reason || t.id, status: t.status, to: href.ticket(t.id), revision: [t.updated_at, t.later_handoffs?.last_at ?? 0],
      })),
    ]
    return { items, pending: items.filter(i => !['resolved','cancelled','closed'].includes(i.status)) }
  }, [cases.data, tickets.data, operations])
  return { items, pending, failed: cases.isError || tickets.isError, loading: cases.isLoading || tickets.isLoading }
}

// The API tracks ticket delivery, not whether this employee has opened the inbox.
// Only keep identifiers and versions seen in the current tab, never ticket text.
export function NotificationBell({ base, expanded, open }: { base: string; expanded: boolean; open: Open }) {
  const en = useT().lang === 'en'
  const actor = useEmployee()
  const { pending, failed, loading } = useInbox(base, true)
  const key = JSON.stringify([base, actor?.instance, actor?.actor_id, actor?.auth_version])
  const storageKey = 'helpdesk.inbox.' + key
  const [seen, setSeen] = useState<Set<string>>(() => {
    try {
      const saved = JSON.parse(sessionStorage.getItem(storageKey) || '[]')
      return new Set(Array.isArray(saved) ? saved : [])
    } catch { return new Set() }
  })
  const revisions = useMemo(() => pending.map(item => JSON.stringify([item.to, item.status, ...item.revision])), [pending])
  const unread = revisions.some(id => !seen.has(id))
  useEffect(() => {
    if (!expanded || loading || failed) return
    setSeen(new Set(revisions))
    try { sessionStorage.setItem(storageKey, JSON.stringify(revisions)) } catch { /* keep in memory */ }
  }, [expanded, loading, failed, storageKey, revisions])
  const title = en ? 'Notifications' : '通知'
  const updates = en ? 'New ticket updates' : '有新的工单动态'
  return <button className="icon-btn desk-bell" aria-label={title} aria-haspopup="dialog"
    aria-expanded={expanded} title={unread ? updates : title} aria-description={unread ? updates : undefined}
    onClick={() => open('notifications')}>
    <Icon name="bell" size={18} />
    {unread && <span className="desk-unread" aria-hidden="true" />}
  </button>
}

function Inbox({ base, close }: { base: string; close?: () => void }) {
  const { pending, failed, loading } = useInbox(base)
  const en = useT().lang === 'en'
  return <>
    {pending.slice(0, close ? undefined : 6).map(i => <a key={i.to} onClick={close} className="desk-row" href={i.to}>
      <Icon name="ticket" /><span>{i.title}</span><small>{i.id}</small><StatusChip status={i.status} /><Icon name="right" size={14} />
    </a>)}
    {failed ? <p role="status">{en ? 'Some tickets could not be loaded.' : '部分工单无法加载。'}</p>
      : !pending.length && <p>{loading ? '…' : en ? 'No pending tickets.' : '暂无待处理工单。'}</p>}
  </>
}

export type Recents = { recent: Recent[]; resume: (r: Recent) => void; busy: boolean }
function RecentList({ recent, resume, busy }: Recents) {
  const en = useT().lang === 'en'
  return recent.length ? recent.map(r => <button key={r.id} className="desk-row" onClick={() => resume(r)} disabled={busy}>
    <Icon name="chat" /><span>{r.title}</span><Icon name="right" size={14} />
  </button>) : <p>{en ? 'No recent conversations in this session.' : '当前会话暂无最近对话。'}</p>
}

export function Home({ base, ...recents }: Recents & { base: string }) {
  const en = useT().lang === 'en'
  return <div className="page scroll"><div className="desk-home">
    <section><h2>{en ? 'Needs attention' : '待处理'}<a href={href.tickets()}>{en ? 'All tickets' : '全部工单'} →</a></h2>
      <Inbox base={base} /></section>
    <section><h2>{en ? 'Recent conversations' : '最近对话'}</h2><RecentList {...recents} /></section>
  </div></div>
}

function Search({ base, close, recent, busy, resume }: Recents & { base: string; close: () => void }) {
  const { t, lang } = useT()
  const en = lang === 'en'
  const [text, setText] = useState('')
  const [term, setTerm] = useState('')
  const q = text.trim().toLowerCase()
  useEffect(() => {
    const timer = setTimeout(() => setTerm(q), 250)
    return () => clearTimeout(timer)
  }, [q])
  const docs = useQuery({ queryKey: ['knowledge-documents', base, term, ''], queryFn: () => api.documents(base, term, ''), enabled: !!term, retry: false })
  const { items } = useInbox(base)
  const rows = [
    ...pages.map(([id, icon, to]) => ({ title: t(`nav.${id}`), icon, to })),
    { title: t('nav.settings'), icon: 'settings', to: href.settings() },
    ...items.map(i => ({ title: i.id + ' · ' + i.title, icon: 'ticket', to: i.to })),
  ].filter(r => r.title.toLowerCase().includes(q))
  const chats = recent.filter(r => r.title.toLowerCase().includes(q))
  const documents = q && q === term ? docs.data?.documents ?? [] : []
  return <>
    <input className="field" type="search" autoFocus aria-label={en ? 'Search' : '搜索'} placeholder={en ? 'Search workspace…' : '搜索工作区…'}
      value={text} onChange={e => setText(e.target.value)} />
    {rows.map(r => <a key={r.to} className="desk-row" href={r.to} onClick={close}><Icon name={r.icon} /><span>{r.title}</span></a>)}
    {!!chats.length && <RecentList recent={chats} busy={busy} resume={resume} />}
    {documents.map(d => <a key={d.id} className="desk-row" href={href.document(d.id)} onClick={close}><Icon name="book" /><span>{d.display_title || d.title}</span></a>)}
    {!rows.length && !chats.length && !documents.length && <p>{docs.isFetching || q !== term ? '…' : en ? 'No matches.' : '没有匹配项。'}</p>}
  </>
}

export function DeskPopup({ mode, base, view, open, ...recents }: Recents & { mode: Popup; base: string; view: View; open: Open }) {
  const ref = useRef<HTMLDialogElement>(null)
  const { lang, t } = useT()
  const en = lang === 'en'
  const logout = useContext(LogoutContext)
  const actor = useEmployee()
  const close = () => open(null)
  useEffect(() => {
    const el = ref.current!
    el.showModal()
    el.querySelector<HTMLInputElement>('input[type=search]')?.focus()
    return () => el.close()
  }, [])
  const title = { menu: '', search: en ? 'Search' : '搜索', recent: en ? 'Recent conversations' : '最近对话',
    notifications: en ? 'Notifications' : '通知', profile: actor?.actor_id }[mode]
  return <dialog ref={ref} className={mode === 'menu' ? 'desk-menu' : 'desk-dialog'} data-mode={mode} aria-label={title || t('nav.section.workbench')}
    onCancel={close} onClick={e => {
      if (e.target !== e.currentTarget) return
      const r = e.currentTarget.getBoundingClientRect()
      if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) close()
    }}>
    {mode === 'menu' ? <Navigation base={base} view={view} open={open} close={close} /> : <>
      <h2>{title}<button className="icon-btn" aria-label={en ? 'Close' : '关闭'} onClick={close}><Icon name="close" /></button></h2>
      {mode === 'search' && <Search base={base} close={close} {...recents} />}
      {mode === 'recent' && <RecentList {...recents} />}
      {mode === 'notifications' && <Inbox base={base} close={close} />}
      {mode === 'profile' && <>
        <p>{actor?.roles.join(' · ')}</p>
        <a href={href.settings()} onClick={close} className="desk-row"><Icon name="settings" />{t('nav.settings')}</a>
        <button disabled={!logout} className="desk-row" onClick={() => { close(); logout?.() }}><Icon name="arrow" />{en ? 'Sign out' : '退出登录'}</button>
      </>}
    </>}
  </dialog>
}

export function Preferences({ appearance, change, auto, setAuto, children }: {
  appearance: Appearance; change: (v: Appearance) => void; auto: boolean; setAuto: (v: boolean) => void; children: ReactNode
}) {
  const { lang, setLang, t } = useT()
  const { admin } = usePermissions()
  const en = lang === 'en'
  return <div className="page scroll"><div className="desk-home desk-settings">
    <section>
      <label>{en ? 'Language' : '语言'}<select value={lang} onChange={e => setLang(e.target.value === 'zh' ? 'zh' : 'en')}>
        <option value="en">English</option><option value="zh">中文</option></select></label>
      <label>{en ? 'Appearance' : '外观'}<select value={appearance} onChange={e => change(e.target.value as Appearance)}>
        <option value="light">{en ? 'Light' : '浅色'}</option><option value="dark">{en ? 'Dark' : '深色'}</option>
        <option value="system">{en ? 'System' : '跟随系统'}</option></select></label>
      <label>{en ? 'Start page' : '启动页'}<select defaultValue={globalThis.localStorage?.getItem('helpdesk.start') || 'chat'}
        onChange={e => globalThis.localStorage?.setItem('helpdesk.start', e.target.value)}>
        {(['chat','home','tickets'] as const).map(v => <option key={v} value={v}>{t(`nav.${v}`)}</option>)}</select></label>
      <label>{en ? 'Open System Explorer with conversations' : '对话时自动打开执行详情'}
        <input type="checkbox" role="switch" checked={auto} onChange={e => setAuto(e.target.checked)} /></label>
      {children}
    </section>
    <section><h2>{en ? 'Diagnostics' : '诊断'}</h2>
      {admin && <a className="desk-row" href={href.admin()}><Icon name="settings" />{t('nav.admin')}</a>}
      {admin && <a className="desk-row" href={href.admin('inspector')}><Icon name="nodes" />{t('in.title')}</a>}
      <a className="desk-row" href={href.dataHistory()}><Icon name="db" />{en ? 'Query history' : '查询历史'}</a>
    </section>
  </div></div>
}
