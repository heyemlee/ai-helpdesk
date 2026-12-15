import { ScopeFields } from './PolicyFields'
import type { PolicyScope } from '@/api/types'
import { useEffect, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { AnswerSources, CachedSources } from './SystemExplorer'
import type { Selection } from '@/lib/explorer'
import { MessageBubble } from './MessageBubble'
import { Icon, type IconName } from './Icon'
import type { ChatMaterials, ChatMessage } from '@/hooks/useChatStream'
import type { Attachment, CaseSummary, HealthResponse, RoutingConfig } from '@/api/types'
import { caseApi } from '@/api/client'
import { AttachmentView, useAttachmentUpload } from './Attachments'
import './composer.css'
import { useT } from '@/i18n'
import type { Key } from '@/i18n/catalog'

/**
 * 一条消息最多多少字，和后端 `MAX_MESSAGE_CHARS`（backend/app/api/main.py）是同一个数，超过的
 * 后端直接 422。按字符数算（表情算一个），和后端的 len 一致；`.length` 会把表情算成两个。
 *
 * 不用 textarea 的 maxLength：粘贴一大段时浏览器会悄悄截掉尾巴，员工发出去的是半截话自己还不知道。
 * 这里照收，超了就说超了多少、先不让发。
 */
export const MAX_MESSAGE_CHARS = 4000

/**
 * 示例问题：知识问答、订单查询两类各有代表。按钮上是一行短标签，点一下把完整问题
 * 填进输入框，不直接发——订单那条带着占位的单号，本来就得先改成真的，所以填进去后
 * 把占位选中，直接打单号就替换掉。
 *
 * 订单那条只在业务数据接上时给。后端明说没接（客户实例那种）就不给一个注定查不到的例子；
 * 没报（老版本）照常给，和「可以查询什么」里只说"没报"一个口径，不替它猜。
 */
const SAMPLES: Array<{ question: Key; label: Key; icon: IconName; needsData?: boolean }> = [
  { question: 'cw.sample.1', label: 'cw.chip.1', icon: 'pulse', needsData: true },
  { question: 'cw.sample.3', label: 'cw.chip.3', icon: 'arrow' },
  { question: 'cw.sample.4', label: 'cw.chip.4', icon: 'book' },
  { question: 'cw.sample.2', label: 'cw.chip.2', icon: 'checklist' },
]

/**
 * 「可以查询什么」：三类问题各自从哪里得到答案。
 *
 * 订单数据那一条照 /health 的 capabilities 说话——这个工作台接没接业务数据
 * 是部署决定的，写死"可以查订单"的话，没接的那套环境里员工会白等一个查不到的答案。
 * 后端没报（老版本）就说没报，不替它猜。
 */
export function ScopeGuide({ capabilities }: { capabilities?: HealthResponse['capabilities'] }) {
  const { t } = useT()
  const dataKey: Key = capabilities === undefined ? 'cw.scope.data.unknown'
    : capabilities.business_data ? 'cw.scope.data.on' : 'cw.scope.data.off'
  return (
    <div className="scope">
      <dl className="scope-list">
        <div className="scope-item">
          <dt><Icon name="book" size={16} />{t('cw.scope.kb.title')}</dt>
          <dd>{t('cw.scope.kb.body')}</dd>
        </div>
        <div className="scope-item">
          <dt><Icon name="pulse" size={16} />{t('cw.scope.data.title')}</dt>
          <dd>{t(dataKey)}</dd>
        </div>
        <div className="scope-item">
          <dt><Icon name="person" size={16} />{t('cw.scope.human.title')}</dt>
          <dd>{t('cw.scope.human.body')}</dd>
        </div>
      </dl>
      <p className="scope-limits"><Icon name="shield" size={14} />{t('cw.scope.limits')}</p>
    </div>
  )
}

export function ChatPanel({ messages, busy, onSend, onInspect, inspected, activeSource, explain, restoring, capabilities, routingConfig, base, caseId, onCaseChange }: {
  messages: ChatMessage[]
  busy: boolean
  onSend: (text: string, materials?: ChatMaterials) => void | Promise<boolean>
  onInspect: (m: ChatMessage, selection?: Selection) => void
  inspected?: ChatMessage
  activeSource?: string
  explain?: boolean
  /** 正在从服务端拉刷新前的历史 */
  restoring?: boolean
  capabilities?: HealthResponse['capabilities']
  routingConfig?: RoutingConfig
  base?: string
  caseId?: string
  onCaseChange?: (id: string) => void
}) {
  const { t, lang } = useT(), en = lang === 'en'
  const [draft, setDraft] = useState('')
  const [policyScope, setPolicyScope] = useState<PolicyScope>({})
  const [toolsOpen, setToolsOpen] = useState(!!caseId)
  const [scopeOpen, setScopeOpen] = useState(false)
  const [attachments, setAttachments] = useState<Attachment[]>([])
  const [uploading, setUploading] = useState(false)
  const files = useAttachmentUpload({ base: base || '/api', value: attachments, onChange: setAttachments, onBusy: setUploading })
  const [caseChoice, setCaseChoice] = useState(caseId || '')
  const [caseList, setCaseList] = useState<CaseSummary[]>([])
  const [issueType, setIssueType] = useState<CaseSummary['issue_type']>('general')
  useEffect(() => {
    if (caseId) { setCaseChoice(caseId); setToolsOpen(true) }
  }, [caseId])
  useEffect(() => {
    if (!base || !toolsOpen) return
    let current = true
    void caseApi.list(base).then(r => { if (current) setCaseList(r.tickets) }).catch(() => {})
    return () => { current = false }
  }, [base, caseId, toolsOpen])
  const listRef = useRef<HTMLDivElement>(null)
  const areaRef = useRef<HTMLTextAreaElement>(null)
  const followLatest = useRef(true)
  const [awayFromBottom, setAwayFromBottom] = useState(false)

  // Follow streaming output only while the reader remains near the latest reply.
  useEffect(() => {
    if (followLatest.current) listRef.current?.scrollTo({ top: messages.length ? listRef.current.scrollHeight : 0 })
  }, [messages, explain])

  const grow = () => {
    const el = areaRef.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, 200)}px`
  }

  const restoredCount = messages.filter((m) => m.restored).length

  // 空对话时输入框居中，标题在上、例子在下；发出第一条就去掉，输入框落回底部。
  // 两种状态用的是同一个输入框，只换样式——换成两处各渲染一个的话，
  // 发出第一条那一下 textarea 重新挂载，焦点就丢了。
  const empty = messages.length === 0 && !restoring
  const samples = SAMPLES.filter((s) => !s.needsData || capabilities?.business_data !== false)

  const fill = (question: Key) => {
    const text = t(question)
    // 先同步提交新值，再在同一个点击里选中占位
    flushSync(() => setDraft(text))
    const el = areaRef.current
    if (!el) return
    el.focus()
    const slot = t('cw.sample.slot')
    const at = text.indexOf(slot)
    if (at >= 0) el.setSelectionRange(at, at + slot.length)
    else el.setSelectionRange(text.length, text.length)
    grow()
  }

  // 发出去的是去掉首尾空白的那段，按它数
  const over = [...draft.trim()].length - MAX_MESSAGE_CHARS
  const attachDisabled = busy || !!restoring || files.uploading || files.full
  const scopeCount = (['product', 'region', 'audience', 'as_of'] as const).filter(key => policyScope[key]).length

  const submit = async () => {
    const text = draft.trim()
    if ((!text && !attachments.length) || (attachments.length > 0 && !caseChoice) || busy || uploading || restoring || over > 0) return
    followLatest.current = true
    setAwayFromBottom(false)
    const result = onSend(text, { attachments, caseChoice, issueType, policyScope })
    if (result instanceof Promise ? await result : true) { setDraft(''); setAttachments([]) }
    requestAnimationFrame(grow)
  }

  return (
    <>
      <div className={empty ? 'thread scroll is-empty' : 'thread scroll'} ref={listRef} onScroll={() => {
        const el = listRef.current!
        const away = el.scrollHeight - el.scrollTop - el.clientHeight > 100
        followLatest.current = !away
        setAwayFromBottom(away)
      }}>
        {messages.length === 0 && restoring ? (
          // 拉历史的那一两秒别闪一下空态——空态会被读成「这是个新会话」
          <div className="thread-inner">
            <div className="thinking"><span className="pulse" />{t('cw.restoring')}</div>
          </div>
        ) : messages.length === 0 ? (
          <div className="thread-empty">
            <h2>{t('cw.empty.title')}</h2>
          </div>
        ) : (
          <div className="thread-inner">
            {restoredCount > 0 && (
              <p className="note neutral" style={{ marginBottom: 16 }}>
                {t('cw.restored', { n: restoredCount })}
              </p>
            )}
            {messages.map((m) => (
              <div key={m.id} className="desk-turn"><div className="attachment-grid">{m.attachments?.map(a => <AttachmentView key={a.id} base={base || '/api'} id={a.id} name={a.filename} />)}</div>
                <MessageBubble message={m} explain={explain} base={base} routingConfig={routingConfig} onInspect={() => onInspect(m)}
                  sources={m.restored && m.turnId && base
                    ? <CachedSources base={base} message={m} active={inspected?.id === m.id ? activeSource : undefined}
                        select={target => onInspect(m, target)} />
                    : <AnswerSources message={m} active={inspected?.id === m.id ? activeSource : undefined}
                        select={target => onInspect(m, target)} />} />
                {m.role === 'assistant' && messages.length > 2 && <button className="icon-btn desk-inspect" aria-pressed={inspected?.id === m.id}
                  aria-label="System Explorer" title="System Explorer" onClick={() => onInspect(m)}><Icon name="nodes" size={16} /></button>}
              </div>
            ))}
          </div>
        )}
      </div>

      <div className={empty ? 'composer-wrap is-empty' : 'composer-wrap'}>
        {awayFromBottom && messages.length > 0 && <button className="btn btn-secondary latest-message" onClick={() => {
          followLatest.current = true
          setAwayFromBottom(false)
          listRef.current?.scrollTo({ top: listRef.current.scrollHeight, behavior: 'smooth' })
        }}>{t('cw.latest')} ↓</button>}
        <form className="composer" onSubmit={(e) => { e.preventDefault(); submit() }}>
          {/* 图片预览和上传状态放在文本框上面，只在有内容时出现 */}
          {(attachments.length > 0 || files.uploading || files.error) && (
            <div className="composer-attachments">
              {attachments.map(a => (
                <div key={a.id} className="composer-attachment">
                  <AttachmentView compact base={base || '/api'} id={a.id} name={a.filename} />
                  <button type="button" className="composer-attachment-remove" disabled={busy || uploading}
                    title={en ? 'Remove from message' : '从消息移除'} aria-label={en ? 'Remove from message' : '从消息移除'}
                    onClick={() => files.remove(a.id)}><Icon name="close" size={12} /></button>
                </div>
              ))}
              {files.uploading && <p role="status">{en ? 'Uploading…' : '正在上传…'}</p>}
              {files.error && <p role="alert">{files.error}</p>}
              {files.retryable && <button type="button" className="composer-tool" onClick={files.retryUpload}>{en ? 'Retry upload' : '重试上传'}</button>}
              {attachments.length > 0 && !caseChoice && <p role="status" className="composer-attachments-ask">{en ? 'Choose a problem for these images.' : '请为图片选择已有问题或新建问题。'}</p>}
              {attachments.length > 0 && <p className="composer-attachments-hint">{files.hint}</p>}
            </div>
          )}
          <button type="button" aria-label={en ? 'Message options' : '消息选项'} className="desk-plus"
            aria-expanded={toolsOpen} aria-controls="desk-tools" data-active={!!caseChoice || !!scopeCount || !!attachments.length}
            onClick={() => setToolsOpen(!toolsOpen)}><Icon name={toolsOpen ? 'close' : 'plus'} /></button>
          <label className="sr-only" htmlFor="draft">{t('cw.composeLabel')}</label>
          <textarea
            id="draft" ref={areaRef} rows={1} value={draft} disabled={restoring}
            placeholder={empty ? en ? 'Ask AI Helpdesk…' : '提问…' : en ? 'Ask a follow-up…' : '继续提问…'}
            onChange={(e) => { setDraft(e.target.value); grow() }}
            onKeyDown={(e) => {
              // 输入法组合中的 Enter 是「确认候选」，不是「发送」。少了 isComposing
              // 这一判，中文用户每打完一个词按 Enter 上屏就会把半截问题发出去——
              // 而且是真发：一整轮编排、几秒 LLM、可能还建一张工单。
              // 英文输入和粘贴走不到组合态，所以只有中文/日文/韩文用户会踩到。
              if (e.nativeEvent.isComposing) return
              if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); submit() }
            }}
          />
          {/* 一行工具栏：左边是这条消息的附加选项，右边是发送。下拉框仍是原生 select，只换了外观 */}
          <div className="composer-bar">
            <div className="composer-tools" id="desk-tools" hidden={!toolsOpen}>
              <label className={attachDisabled ? 'composer-tool composer-attach is-disabled' : 'composer-tool composer-attach'}
                title={`${en ? 'Add order or delivery image' : '添加订单、标签或配送图片'} · ${files.hint}`}>
                <Icon name="plus" size={16} />
                <span className="composer-attach-label">{en ? 'Add image' : '添加图片'}</span>
                <input className="sr-only" type="file" accept="image/png,image/jpeg,image/webp" disabled={attachDisabled} onChange={files.pick} />
              </label>
              <label className="composer-tool composer-select" title={en ? 'Link to problem' : '关联问题'}>
                <span className="sr-only">{en ? 'Link to problem' : '关联问题'}</span>
                <select value={caseChoice} disabled={busy || uploading} onChange={e => {
                  setCaseChoice(e.target.value); if (e.target.value !== 'new') onCaseChange?.(e.target.value)
                }}><option value="">{en ? 'Ordinary question' : '普通咨询'}</option><option value="new">{en ? 'New problem' : '新建问题'}</option>
                  {caseId && !caseList.some(c => c.id === caseId) && <option value={caseId}>{caseId}</option>}
                  {caseList.map(c => <option key={c.id} value={c.id}>{c.id} · {c.issue_type}</option>)}
                </select>
              </label>
              {caseChoice === 'new' && <label className="composer-tool composer-select" title={en ? 'Issue type' : '问题类型'}>
                <span className="sr-only">{en ? 'Issue type' : '问题类型'}</span>
                <select value={issueType} onChange={e => setIssueType(e.target.value as typeof issueType)}>
                  <option value="general">{en ? 'General' : '一般问题'}</option><option value="order">{en ? 'Order' : '订单问题'}</option>
                  <option value="missing_parts">{en ? 'Missing parts' : '缺件'}</option><option value="wrong_item">{en ? 'Wrong item' : '错货'}</option>
                </select>
              </label>}
              <button type="button" className="composer-tool" aria-expanded={scopeOpen} aria-controls="composer-scope"
                onClick={() => setScopeOpen(open => !open)}>
                <Icon name="settings" size={14} />{en ? 'Policy scope' : '政策适用条件'}
                {scopeCount > 0 && <span className="composer-tool-count">{scopeCount}</span>}
              </button>
            </div>
            <span className="composer-keyboard">{busy ? t('cw.busy') : t('cw.keyboard')}</span>
            <button className="send" type="submit" disabled={busy || uploading || restoring || (!draft.trim() && !attachments.length) || (attachments.length > 0 && !caseChoice) || over > 0} aria-label={t('cw.send')}>
              <Icon name="send" size={18} />
            </button>
          </div>
          {/* 这几个输入框在 form 里：拦住 Enter，否则填完一格回车就把消息发出去了 */}
          {toolsOpen && scopeOpen && <div id="composer-scope" className="composer-scope"
            onKeyDown={e => { if (e.key === 'Enter') e.preventDefault() }}>
            <ScopeFields value={policyScope} onChange={setPolicyScope} />
          </div>}
        </form>
        {/* 放在输入框下面而不是按钮旁边：按钮旁那行快捷键提示在窄屏和开着检查器时是藏起来的 */}
        {over > 0 && (
          <p className="composer-limit" role="status">{t('cw.tooLong', { n: over, max: MAX_MESSAGE_CHARS })}</p>
        )}
        {empty && (
          <div className="suggestions starters" role="group" aria-label={t('cw.examples')}>
            {samples.map((sample) => (
              <button key={sample.question} type="button" className="suggestion" onClick={() => fill(sample.question)}>
                <Icon name={sample.icon} size={16} /><span>{t(sample.label)}</span><Icon name="right" size={14} />
              </button>
            ))}
          </div>
        )}

      </div>
    </>
  )
}
