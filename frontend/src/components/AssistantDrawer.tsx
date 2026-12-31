import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import { App, Button, Drawer, Input, Popover } from 'antd'
import dayjs from 'dayjs'
import { api, ApiError } from '../api'
import type {
  AssistantConversation,
  AssistantMessageItem,
  AssistantProposal,
  AssistantSource,
  MemoryCorrectionProposal,
  PermissionRequest,
  SecurityRegistrationProposal,
  TriggerProposal,
} from '../types'
import AssistantHistoryPanel from './AssistantHistoryPanel'
import AssistantMarkdown from './AssistantMarkdown'
import AssistantSources from './AssistantSources'

type ChatMessage = AssistantMessageItem & {
  pending?: boolean
  tools?: string[]
  proposals?: AssistantProposal[]
  permissionRequests?: PermissionRequest[]
}

type FocusType = 'today_item' | 'plan' | 'blocker'

interface AssistantFocus {
  type: FocusType
  id: number
  securityId: number | null
  label: string
}

/** 今天页「问助理」派发的条目上下文：type/id 随请求带给后端，prompt 预填输入框。 */
interface AssistantOpenDetail extends AssistantFocus {
  prompt?: string
}

interface SourceMeta {
  sources: string[]
  source_items: AssistantSource[]
}

const SECURITY_PATH = /^\/security\/(\d+)/
const QUICK_SECURITY = [
  '总结这只票的最新研报',
  '它现在的估值在什么位置',
  '研报里的失效条件是什么',
  '最近有哪些公告',
]
const QUICK_GLOBAL = ['我现在持仓怎么样', '自选里有哪些还没深研', '现在有哪些到价提醒']
const FOLLOWUP_TODAY = [
  '这条推荐为什么进我的名单',
  '它和我的哪条口径对上了',
  '这条推荐的失效条件是什么',
]
const FOLLOWUP_PLAN = ['这个计划现在进展到哪了', '这个计划有哪些待处理阻碍', '下一步该核对什么']
const FOLLOWUP_BLOCKER = ['这个阻碍卡在哪', '有什么办法解除这个阻碍', '它影响了哪个计划']

function isAbortError(err: unknown): boolean {
  return (
    typeof err === 'object' &&
    err !== null &&
    'name' in err &&
    (err as { name?: string }).name === 'AbortError'
  )
}

/** 4xx 是请求本身被拒（配额/参数/权限），重试没意义；5xx 与网络错误可重试。 */
function isRetryableError(err: unknown): boolean {
  if (isAbortError(err)) return false
  if (err instanceof ApiError) return err.status >= 500
  return true
}

/** 新接口带 source_items；兼容旧服务端只回 sources 字符串数组。 */
function eventSources(
  sources: string[] | undefined,
  items: AssistantSource[] | undefined,
): SourceMeta {
  const list = items && items.length ? items : (sources ?? []).map((label) => ({ label }))
  const labels = list.map((item) => item.label)
  return { sources: labels, source_items: list }
}

async function writeClipboard(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch {
    // 非安全上下文或没授权时走 textarea 兜底
  }
  try {
    const area = document.createElement('textarea')
    area.value = text
    area.setAttribute('readonly', '')
    area.style.position = 'fixed'
    area.style.opacity = '0'
    document.body.appendChild(area)
    area.select()
    const ok = document.execCommand('copy')
    document.body.removeChild(area)
    return ok
  } catch {
    return false
  }
}

/** 助理回答下的小表单：记进框架（待确认候选）或直接记进记忆。 */
function NoteForm({
  text,
  saving,
  placeholder,
  saveLabel,
  maxLength = 300,
  onChange,
  onSave,
  onCancel,
}: {
  text: string
  saving: boolean
  placeholder: string
  saveLabel: string
  maxLength?: number
  onChange: (value: string) => void
  onSave: () => void
  onCancel: () => void
}) {
  return (
    <div className="assistant-candidate-pop">
      <Input.TextArea
        value={text}
        onChange={(event) => onChange(event.target.value)}
        placeholder={placeholder}
        autoSize={{ minRows: 2, maxRows: 4 }}
        maxLength={maxLength}
      />
      <div className="assistant-candidate-foot">
        <Button type="text" size="small" onClick={onCancel}>
          取消
        </Button>
        <Button
          type="primary"
          size="small"
          loading={saving}
          disabled={!text.trim()}
          onClick={onSave}
        >
          {saveLabel}
        </Button>
      </div>
    </div>
  )
}

/** 助理给出的到价提醒建议卡：只有用户点「确认创建」才会真正写库。 */
function TriggerProposalCard({ proposal }: { proposal: TriggerProposal }) {
  const { message } = App.useApp()
  const [saving, setSaving] = useState(false)
  const [createdId, setCreatedId] = useState<number | null>(null)
  const [ignored, setIgnored] = useState(false)
  const priceText = Number(proposal.target_price).toLocaleString('zh-CN', {
    maximumFractionDigits: 3,
  })
  const rule =
    proposal.direction === 'at_or_below'
      ? `现价跌到 ${priceText} 或以下时提醒`
      : `现价涨到 ${priceText} 或以上时提醒`
  const confirm = async () => {
    setSaving(true)
    try {
      const created = await api.triggerCreate({
        security_id: proposal.security_id,
        direction: proposal.direction,
        target_price: proposal.target_price,
        note: proposal.note,
      })
      setCreatedId(created.id)
      message.success('提醒设好了')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '设提醒失败')
    } finally {
      setSaving(false)
    }
  }
  if (ignored) return null
  return (
    <div className="assistant-proposal">
      <div className="assistant-proposal-head">
        <span className="assistant-proposal-title">到价提醒建议 · {proposal.security_name}</span>
        <span className="assistant-proposal-side">{proposal.security_symbol}</span>
      </div>
      <div className="assistant-proposal-rule">
        {rule}
        {proposal.note ? `（${proposal.note}）` : ''}
      </div>
      <div className="assistant-proposal-actions">
        {createdId != null ? (
          <span className="assistant-proposal-done">已创建提醒 #{createdId}</span>
        ) : (
          <>
            <button
              type="button"
              className="assistant-proposal-confirm"
              disabled={saving}
              onClick={() => void confirm()}
            >
              {saving ? '创建中…' : '确认创建提醒'}
            </button>
            <button
              type="button"
              className="assistant-proposal-ignore"
              onClick={() => setIgnored(true)}
            >
              忽略
            </button>
          </>
        )}
      </div>
    </div>
  )
}

/** 助理的补登记确认卡：只写了一条待批准记录，点「确认补登记」才写标的表。 */
function SecurityRegistrationCard({
  proposal,
}: {
  proposal: SecurityRegistrationProposal
}) {
  const { message } = App.useApp()
  const [saving, setSaving] = useState(false)
  const [done, setDone] = useState<{ securityId: number | null } | null>(null)
  const [ignored, setIgnored] = useState(false)
  const confirm = async () => {
    setSaving(true)
    try {
      const result = await api.securityRegistrationApprove(proposal.request_id)
      setDone({ securityId: result.security?.id ?? result.record.security_id })
      message.success('已补登记为公募 REIT')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '补登记失败')
    } finally {
      setSaving(false)
    }
  }
  const decline = async () => {
    setSaving(true)
    try {
      await api.securityRegistrationReject(proposal.request_id)
      setIgnored(true)
      message.info('已记录为暂不登记')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '操作失败')
    } finally {
      setSaving(false)
    }
  }
  if (ignored) return null
  const industry = proposal.proposed_industry || 'REIT'
  return (
    <div className="assistant-proposal assistant-registration-proposal">
      <div className="assistant-proposal-head">
        <span className="assistant-proposal-title">
          补登记确认 · {proposal.name}
        </span>
        <span className="assistant-proposal-side">{proposal.symbol}</span>
      </div>
      <div className="assistant-proposal-rule">
        代码 {proposal.code} · 市场 {proposal.market || 'A'} · 推测板块 {industry}
      </div>
      <div className="assistant-proposal-rule">
        原因：{proposal.reason || '用户要求补登记为公募 REIT'}
      </div>
      <div className="assistant-proposal-actions">
        {done ? (
          <span className="assistant-proposal-done">
            已补登记为 REIT{done.securityId ? ` #${done.securityId}` : ''}
            ，可在设置 → 标的补登记记录里查看或撤销
          </span>
        ) : (
          <>
            <button
              type="button"
              className="assistant-proposal-confirm"
              disabled={saving}
              onClick={() => void confirm()}
            >
              {saving ? '处理中…' : '确认补登记'}
            </button>
            <button
              type="button"
              className="assistant-proposal-ignore"
              disabled={saving}
              onClick={() => void decline()}
            >
              暂不登记
            </button>
          </>
        )}
      </div>
    </div>
  )
}

/** 助理的记忆纠正确认卡：带日期和用户原话，只有点「确认写入」才写进「偏好与纠正」。 */
function MemoryCorrectionCard({ proposal }: { proposal: MemoryCorrectionProposal }) {
  const { message } = App.useApp()
  const [saving, setSaving] = useState(false)
  const [written, setWritten] = useState(false)
  const [ignored, setIgnored] = useState(false)
  const section = proposal.section || '偏好与纠正'
  const confirm = async () => {
    setSaving(true)
    try {
      await api.memoryCorrection({
        quote: proposal.quote,
        content: proposal.content,
        date: proposal.date,
      })
      setWritten(true)
      message.success(`已写进「${section}」`)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '写入失败')
    } finally {
      setSaving(false)
    }
  }
  if (ignored) return null
  return (
    <div className="assistant-proposal assistant-memory-correction">
      <div className="assistant-proposal-head">
        <span className="assistant-proposal-title">记忆纠正确认 · 写入「{section}」</span>
        <span className="assistant-proposal-side">{proposal.date}</span>
      </div>
      <div className="assistant-proposal-rule">你说：{proposal.quote}</div>
      <div className="assistant-proposal-rule">记为：{proposal.content}</div>
      <div className="assistant-proposal-actions">
        {written ? (
          <span className="assistant-proposal-done">
            已写入「{section}」，可在设置 → 记忆里查看或恢复历史
          </span>
        ) : (
          <>
            <button
              type="button"
              className="assistant-proposal-confirm"
              disabled={saving}
              onClick={() => void confirm()}
            >
              {saving ? '写入中…' : '确认写入'}
            </button>
            <button
              type="button"
              className="assistant-proposal-ignore"
              onClick={() => setIgnored(true)}
            >
              忽略
            </button>
          </>
        )}
      </div>
    </div>
  )
}

/** 助理的权限申请卡：只有用户点「允许，长期有效」才写入授权，之后同类操作不再申请。 */
function PermissionRequestCard({
  request,
  onGranted,
}: {
  request: PermissionRequest
  onGranted?: () => void
}) {
  const { message } = App.useApp()
  const [saving, setSaving] = useState(false)
  const [granted, setGranted] = useState(false)
  const [ignored, setIgnored] = useState(false)
  const grant = async () => {
    setSaving(true)
    try {
      await api.assistantGrantPermission(request.permission)
      setGranted(true)
      message.success(`已允许「${request.label}」，长期有效`)
      onGranted?.()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '授权失败')
    } finally {
      setSaving(false)
    }
  }
  if (ignored) return null
  return (
    <div className="assistant-proposal">
      <div className="assistant-proposal-head">
        <span className="assistant-proposal-title">权限申请 · {request.label}</span>
        <span className="assistant-proposal-side">{request.permission}</span>
      </div>
      <div className="assistant-proposal-rule">{request.description}</div>
      {request.reason ? (
        <div className="assistant-proposal-rule">原因：{request.reason}</div>
      ) : null}
      <div className="assistant-proposal-actions">
        {granted ? (
          <span className="assistant-proposal-done">已允许 · 长期有效</span>
        ) : (
          <>
            <button
              type="button"
              className="assistant-proposal-confirm"
              disabled={saving}
              onClick={() => void grant()}
            >
              {saving ? '授权中…' : '允许，长期有效'}
            </button>
            <button
              type="button"
              className="assistant-proposal-ignore"
              onClick={() => setIgnored(true)}
            >
              暂不允许
            </button>
          </>
        )}
      </div>
    </div>
  )
}

/**
 * 全局「AI 助理」入口 + 右侧抽屉：只读问答，对话存本地库。
 * 个股页打开时自动带入当前股票；回答流式显示、按 Markdown 渲染，可复制/重试/重答最后一条。
 */
export default function AssistantDrawer() {
  const location = useLocation()
  const navigate = useNavigate()
  const { message } = App.useApp()
  const securityId = useMemo(() => {
    const matched = location.pathname.match(SECURITY_PATH)
    return matched ? Number(matched[1]) : null
  }, [location.pathname])

  const [available, setAvailable] = useState(false)
  const [open, setOpen] = useState(false)
  const [conversationId, setConversationId] = useState<number | null>(null)
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [input, setInput] = useState('')
  const [streaming, setStreaming] = useState(false)
  const [error, setError] = useState('')
  const [retryable, setRetryable] = useState(false)
  const [copiedId, setCopiedId] = useState<number | null>(null)
  const [showJump, setShowJump] = useState(false)
  const [contextLabel, setContextLabel] = useState('')
  const [focus, setFocus] = useState<AssistantFocus | null>(null)
  const [pageName, setPageName] = useState('')
  const [historyOpen, setHistoryOpen] = useState(false)
  const [historyItems, setHistoryItems] = useState<AssistantConversation[]>([])
  const [historyLoading, setHistoryLoading] = useState(false)
  const [candidateFor, setCandidateFor] = useState<number | null>(null)
  const [candidateText, setCandidateText] = useState('')
  const [candidateSaving, setCandidateSaving] = useState(false)
  const [candidateIds, setCandidateIds] = useState<Record<number, number>>({})
  const [memoryFor, setMemoryFor] = useState<number | null>(null)
  const [memoryText, setMemoryText] = useState('')
  const [memorySaving, setMemorySaving] = useState(false)
  const [memorySaved, setMemorySaved] = useState<Record<number, boolean>>({})
  const abortRef = useRef<AbortController | null>(null)
  const tempId = useRef(-1)
  const listRef = useRef<HTMLDivElement | null>(null)
  const stickRef = useRef(true)
  const copyTimer = useRef<number | null>(null)

  // 未配置模型就不出现入口；/api/health 不是 JSON（比如被网关拦了）也当不可用
  useEffect(() => {
    let alive = true
    const refresh = (fallbackFalse: boolean) => {
      api
        .health()
        .then((payload) => {
          if (alive) setAvailable(Boolean(payload?.ark_configured))
        })
        .catch(() => {
          if (alive && fallbackFalse) setAvailable(false)
        })
    }
    refresh(true)
    // 在设置页保存模型档案后立刻出现入口，不用整页刷新
    const onChanged = () => refresh(false)
    window.addEventListener('sa-connections-changed', onChanged)
    window.addEventListener('sa-settings-changed', onChanged)
    return () => {
      alive = false
      window.removeEventListener('sa-connections-changed', onChanged)
      window.removeEventListener('sa-settings-changed', onChanged)
    }
  }, [])

  // 个股页打开抽屉时取一次股票名（服务端缓存 120 秒），空态显示「当前上下文：美的集团」
  useEffect(() => {
    if (!open || securityId === null) return
    let alive = true
    api
      .brief(securityId)
      .then((data) => {
        if (alive) setPageName(data.security?.name ?? '')
      })
      .catch(() => {
        if (alive) setPageName('')
      })
    return () => {
      alive = false
    }
  }, [open, securityId])

  useEffect(() => {
    if (securityId === null) setPageName('')
  }, [securityId])

  // 换页时清掉上一条推荐 / 计划 / 阻碍的焦点，避免带着旧条目问新股票
  useEffect(() => {
    setFocus(null)
  }, [location.pathname])

  useEffect(() => {
    const onOpen = (event: Event) => {
      const detail = (event as CustomEvent<AssistantOpenDetail>).detail
      if (!detail || !detail.type || !detail.id) return
      setFocus({
        type: detail.type,
        id: detail.id,
        securityId: detail.securityId ?? null,
        label: detail.label || '',
      })
      setOpen(true)
      setError('')
      setRetryable(false)
      setContextLabel('')
      if (detail.prompt) setInput(detail.prompt)
    }
    window.addEventListener('sa-assistant-open', onOpen)
    return () => window.removeEventListener('sa-assistant-open', onOpen)
  }, [])

  const refreshHistory = useCallback(async () => {
    setHistoryLoading(true)
    try {
      const data = await api.assistantConversations()
      setHistoryItems(data.items)
    } catch {
      message.error('历史对话加载失败')
    } finally {
      setHistoryLoading(false)
    }
  }, [message])

  useEffect(() => {
    if (historyOpen) void refreshHistory()
  }, [historyOpen, refreshHistory])

  // 只有用户没往上翻时才自动跟到底部；上翻阅读历史消息时不抢滚动位置
  useEffect(() => {
    if (!stickRef.current) return
    const node = listRef.current
    if (node) node.scrollTop = node.scrollHeight
  }, [messages])

  useEffect(() => {
    if (!open) return
    stickRef.current = true
    setShowJump(false)
    const node = listRef.current
    if (node) node.scrollTop = node.scrollHeight
  }, [open])

  useEffect(
    () => () => {
      abortRef.current?.abort()
      if (copyTimer.current) window.clearTimeout(copyTimer.current)
    },
    [],
  )

  const handleScroll = () => {
    const node = listRef.current
    if (!node) return
    const distance = node.scrollHeight - node.scrollTop - node.clientHeight
    const stick = distance <= 60
    stickRef.current = stick
    setShowJump(!stick)
  }

  const jumpToBottom = () => {
    const node = listRef.current
    stickRef.current = true
    setShowJump(false)
    if (node) node.scrollTop = node.scrollHeight
  }

  const runSend = useCallback(
    async (question: string, options?: { appendUser?: boolean }) => {
      if (!question || streaming) return
      const appendUser = options?.appendUser !== false
      setError('')
      setRetryable(false)
      setCopiedId(null)
      stickRef.current = true
      setShowJump(false)
      const replyId = tempId.current--
      const now = new Date().toISOString()
      const replyMessage: ChatMessage = {
        id: replyId,
        role: 'assistant',
        content: '',
        sources: [],
        source_items: [],
        model: '',
        created_at: now,
        pending: true,
      }
      if (appendUser) {
        const userMessage: ChatMessage = {
          id: tempId.current--,
          role: 'user',
          content: question,
          sources: [],
          model: '',
          created_at: now,
        }
        setMessages((prev) => [...prev, userMessage, replyMessage])
      } else {
        setMessages((prev) => [...prev, replyMessage])
      }
      setStreaming(true)
      const controller = new AbortController()
      abortRef.current = controller
      const meta: { start: SourceMeta | null; done: SourceMeta | null } = {
        start: null,
        done: null,
      }
      try {
        await api.assistantChat(
          {
            message: question,
            conversation_id: conversationId ?? undefined,
            security_id: securityId ?? focus?.securityId ?? undefined,
            focus_type: focus?.type,
            focus_id: focus?.id,
          },
          {
            signal: controller.signal,
            onEvent: (event) => {
              if (event.type === 'start') {
                setConversationId(event.conversation_id)
                setContextLabel(event.context_label)
                meta.start = eventSources(event.sources, event.source_items)
              } else if (event.type === 'delta') {
                setMessages((prev) =>
                  prev.map((item) =>
                    item.id === replyId ? { ...item, content: item.content + event.text } : item,
                  ),
                )
              } else if (event.type === 'tool') {
                setMessages((prev) =>
                  prev.map((item) =>
                    item.id === replyId
                      ? { ...item, tools: [...(item.tools ?? []), event.label] }
                      : item,
                  ),
                )
              } else if (event.type === 'proposal') {
                setMessages((prev) =>
                  prev.map((item) =>
                    item.id === replyId
                      ? { ...item, proposals: [...(item.proposals ?? []), event.proposal] }
                      : item,
                  ),
                )
              } else if (event.type === 'permission_request') {
                setMessages((prev) =>
                  prev.map((item) => {
                    if (item.id !== replyId) return item
                    const existing = item.permissionRequests ?? []
                    if (existing.some((row) => row.permission === event.request.permission)) {
                      return item
                    }
                    return { ...item, permissionRequests: [...existing, event.request] }
                  }),
                )
              } else if (event.type === 'error') {
                setError(event.detail)
                setRetryable(true)
              } else if (event.type === 'done') {
                if (event.source_items?.length || event.sources?.length) {
                  meta.done = eventSources(event.sources, event.source_items)
                }
                const resolved = meta.done ?? meta.start
                setMessages((prev) =>
                  prev.map((item) =>
                    item.id === replyId
                      ? {
                          ...item,
                          id: event.message_id ?? item.id,
                          pending: false,
                          sources: resolved?.sources ?? [],
                          source_items: resolved?.source_items ?? [],
                        }
                      : item,
                  ),
                )
              }
            },
          },
        )
      } catch (err) {
        if (!isAbortError(err)) {
          setError(err instanceof Error ? err.message : '发送失败')
          setRetryable(isRetryableError(err))
        }
      } finally {
        const resolved = meta.done ?? meta.start
        setMessages((prev) =>
          prev
            .filter((item) => !(item.id === replyId && !item.content.trim()))
            .map((item) =>
              item.id === replyId
                ? {
                    ...item,
                    pending: false,
                    ...(item.content.trim() && resolved
                      ? { sources: resolved.sources, source_items: resolved.source_items }
                      : {}),
                  }
                : item,
            ),
        )
        setStreaming(false)
        abortRef.current = null
      }
    },
    [conversationId, focus, securityId, streaming],
  )

  const send = useCallback(
    (raw?: string) => {
      const question = (raw ?? input).trim()
      if (!question || streaming) return
      setInput('')
      void runSend(question, { appendUser: true })
    },
    [input, runSend, streaming],
  )

  const regenerate = useCallback(async () => {
    if (streaming) return
    const last = messages[messages.length - 1]
    if (!last || last.role !== 'assistant' || last.id <= 0 || last.pending) return
    setError('')
    setRetryable(false)
    setCopiedId(null)
    stickRef.current = true
    setShowJump(false)
    const previous = last
    const targetId = previous.id
    // 先清空原回答再流式覆盖；失败且没生成任何内容时把旧回答原样放回去
    setMessages((prev) =>
      prev.map((item) =>
        item.id === targetId
          ? {
              ...item,
              content: '',
              sources: [],
              source_items: [],
              tools: [],
              proposals: [],
              permissionRequests: [],
              pending: true,
            }
          : item,
      ),
    )
    setStreaming(true)
    const controller = new AbortController()
    abortRef.current = controller
    const meta: { start: SourceMeta | null; done: SourceMeta | null; received: string } = {
      start: null,
      done: null,
      received: '',
    }
    try {
      await api.assistantRegenerate(targetId, {
        signal: controller.signal,
        onEvent: (event) => {
          if (event.type === 'start') {
            if (event.context_label) setContextLabel(event.context_label)
            meta.start = eventSources(event.sources, event.source_items)
          } else if (event.type === 'delta') {
            meta.received += event.text
            setMessages((prev) =>
              prev.map((item) =>
                item.id === targetId ? { ...item, content: item.content + event.text } : item,
              ),
            )
          } else if (event.type === 'tool') {
            setMessages((prev) =>
              prev.map((item) =>
                item.id === targetId
                  ? { ...item, tools: [...(item.tools ?? []), event.label] }
                  : item,
              ),
            )
          } else if (event.type === 'proposal') {
            setMessages((prev) =>
              prev.map((item) =>
                item.id === targetId
                  ? { ...item, proposals: [...(item.proposals ?? []), event.proposal] }
                  : item,
              ),
            )
          } else if (event.type === 'permission_request') {
            setMessages((prev) =>
              prev.map((item) => {
                if (item.id !== targetId) return item
                const existing = item.permissionRequests ?? []
                if (existing.some((row) => row.permission === event.request.permission)) {
                  return item
                }
                return { ...item, permissionRequests: [...existing, event.request] }
              }),
            )
          } else if (event.type === 'error') {
            setError(event.detail)
            setRetryable(true)
          } else if (event.type === 'done') {
            if (event.source_items?.length || event.sources?.length) {
              meta.done = eventSources(event.sources, event.source_items)
            }
          }
        },
      })
    } catch (err) {
      if (!isAbortError(err)) {
        setError(err instanceof Error ? err.message : '重新生成失败')
        setRetryable(isRetryableError(err))
      }
    } finally {
      const resolved = meta.done ?? meta.start
      if (meta.received.trim()) {
        setMessages((prev) =>
          prev.map((item) =>
            item.id === targetId
              ? {
                  ...item,
                  pending: false,
                  ...(resolved ? { sources: resolved.sources, source_items: resolved.source_items } : {}),
                }
              : item,
          ),
        )
      } else {
        setMessages((prev) =>
          prev.map((item) =>
            item.id === targetId
              ? {
                  ...item,
                  pending: false,
                  content: previous.content,
                  sources: previous.sources,
                  source_items: previous.source_items,
                  permissionRequests: previous.permissionRequests ?? [],
                }
              : item,
          ),
        )
      }
      setStreaming(false)
      abortRef.current = null
    }
  }, [messages, streaming])

  const retry = useCallback(() => {
    if (streaming) return
    const last = messages[messages.length - 1]
    if (last && last.role === 'assistant' && last.id > 0) {
      void regenerate()
      return
    }
    const lastUser = [...messages].reverse().find((item) => item.role === 'user')
    if (!lastUser) return
    // 复用最后一条用户气泡：先去掉尾部没拿到 id 的失败回答，再让后端重新回答同一个问题
    setMessages((prev) => {
      const next = [...prev]
      while (next.length && next[next.length - 1].role === 'assistant' && next[next.length - 1].id <= 0) {
        next.pop()
      }
      return next
    })
    void runSend(lastUser.content, { appendUser: false })
  }, [messages, regenerate, runSend, streaming])

  const stop = () => abortRef.current?.abort()

  const copyMessage = useCallback(
    async (id: number, text: string) => {
      const ok = await writeClipboard(text)
      if (!ok) {
        message.error('复制失败，请手动选择文字复制')
        return
      }
      setCopiedId(id)
      if (copyTimer.current) window.clearTimeout(copyTimer.current)
      copyTimer.current = window.setTimeout(() => setCopiedId(null), 1500)
    },
    [message],
  )

  const openSource = useCallback(
    (target: string) => {
      setOpen(false)
      navigate(target)
    },
    [navigate],
  )

  const priorQuestion = (index: number) => {
    for (let cursor = index - 1; cursor >= 0; cursor -= 1) {
      if (messages[cursor].role === 'user') return messages[cursor].content
    }
    return ''
  }

  const saveCandidate = async (messageId: number) => {
    const text = candidateText.trim()
    if (!text || candidateSaving) return
    setCandidateSaving(true)
    try {
      const saved = await api.assistantCandidate(messageId, text)
      setCandidateIds((prev) => ({ ...prev, [messageId]: saved.id }))
      setCandidateFor(null)
      message.success('已记为待确认候选，暂不生效')
    } catch (err) {
      message.error(err instanceof Error ? err.message : '保存失败')
    } finally {
      setCandidateSaving(false)
    }
  }

  const saveMemory = async (messageId: number) => {
    const text = memoryText.trim()
    if (!text || memorySaving) return
    setMemorySaving(true)
    try {
      await api.assistantMemory(messageId, text)
      setMemorySaved((prev) => ({ ...prev, [messageId]: true }))
      setMemoryFor(null)
      message.success('已记进记忆')
    } catch (err) {
      message.error(err instanceof Error ? err.message : '保存失败')
    } finally {
      setMemorySaving(false)
    }
  }

  const startNew = () => {
    if (streaming) return
    setConversationId(null)
    setMessages([])
    setContextLabel('')
    setFocus(null)
    setError('')
    setRetryable(false)
    setCopiedId(null)
    setShowJump(false)
    stickRef.current = true
    setCandidateFor(null)
    setMemoryFor(null)
  }

  const openConversation = async (id: number) => {
    if (streaming) {
      message.info('正在回答中，先点停止再切换对话')
      return
    }
    setHistoryOpen(false)
    setError('')
    setRetryable(false)
    setCopiedId(null)
    setShowJump(false)
    stickRef.current = true
    try {
      const detail = await api.assistantConversation(id)
      setConversationId(detail.id)
      setMessages(detail.messages.map((item) => ({ ...item })))
      setContextLabel('')
      setFocus(null)
    } catch (err) {
      message.error(err instanceof Error ? err.message : '对话加载失败')
    }
  }

  const removeConversation = async (id: number) => {
    try {
      await api.assistantDeleteConversation(id)
      setHistoryItems((prev) => prev.filter((item) => item.id !== id))
      if (conversationId === id) {
        setConversationId(null)
        setMessages([])
        setContextLabel('')
      }
    } catch (err) {
      message.error(err instanceof Error ? err.message : '删除失败')
    }
  }

  const renameConversation = useCallback(
    async (id: number, title: string): Promise<boolean> => {
      try {
        const updated = await api.assistantRenameConversation(id, title)
        setHistoryItems((prev) =>
          prev.map((item) => (item.id === id ? { ...item, ...updated } : item)),
        )
        message.success('对话已改名')
        return true
      } catch (err) {
        message.error(err instanceof Error ? err.message : '改名失败')
        return false
      }
    },
    [message],
  )

  const lastMessage = messages.length ? messages[messages.length - 1] : null
  const followups = useMemo(() => {
    if (!lastMessage || lastMessage.role !== 'assistant' || lastMessage.pending) return []
    if (!lastMessage.content.trim() || streaming || error) return []
    let pool: string[]
    if (securityId !== null) pool = QUICK_SECURITY
    else if (focus?.type === 'today_item') pool = FOLLOWUP_TODAY
    else if (focus?.type === 'plan') pool = FOLLOWUP_PLAN
    else if (focus?.type === 'blocker') pool = FOLLOWUP_BLOCKER
    else pool = QUICK_GLOBAL
    const lastQuestion =
      [...messages].reverse().find((item) => item.role === 'user')?.content ?? ''
    return pool.filter((question) => question !== lastQuestion).slice(0, 3)
  }, [error, focus, lastMessage, messages, securityId, streaming])

  if (!available) return null
  const quick = securityId !== null ? QUICK_SECURITY : QUICK_GLOBAL
  const shownContext = contextLabel || focus?.label || (securityId !== null && pageName ? pageName : '')
  const historyPanel = (
    <AssistantHistoryPanel
      items={historyItems}
      loading={historyLoading}
      activeId={conversationId}
      onRefresh={() => void refreshHistory()}
      onOpen={(id) => void openConversation(id)}
      onDelete={(id) => void removeConversation(id)}
      onRename={renameConversation}
    />
  )

  return (
    <>
      <button
        type="button"
        className={'assistant-fab' + (location.pathname === '/settings' ? ' assistant-fab--settings' : '')}
        onClick={() => setOpen(true)}
      >
        <svg
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          strokeWidth="1.8"
          strokeLinecap="round"
          strokeLinejoin="round"
          aria-hidden="true"
        >
          <path d="M12 4.5 13.8 9l4.7 1.8-4.7 1.8L12 17l-1.8-4.4L5.5 10.8 10.2 9z" />
        </svg>
        AI 助理
      </button>
      <Drawer
        open={open}
        onClose={() => setOpen(false)}
        placement="right"
        size={420}
        rootClassName="assistant-drawer"
        title="AI 投资助理"
        extra={
          <div className="assistant-head-actions">
            <Button type="text" size="small" onClick={startNew}>
              新对话
            </Button>
            <Popover
              open={historyOpen}
              onOpenChange={setHistoryOpen}
              trigger="click"
              placement="bottomRight"
              rootClassName="assistant-pop"
              content={historyPanel}
            >
              <Button type="text" size="small">
                历史
              </Button>
            </Popover>
          </div>
        }
      >
        <div className="assistant-body">
          {shownContext && (
            <div className="assistant-context">
              <span className="assistant-context-label">当前上下文</span>
              <span className="assistant-context-value" title={shownContext}>
                {shownContext}
              </span>
              {focus ? (
                <button
                  type="button"
                  className="assistant-context-clear"
                  onClick={() => {
                    setFocus(null)
                    setContextLabel('')
                  }}
                >
                  清除
                </button>
              ) : null}
            </div>
          )}
          <div className="assistant-messages-wrap">
            <div className="assistant-messages" ref={listRef} onScroll={handleScroll}>
              {messages.length === 0 ? (
                <div className="assistant-empty">
                  <div className="assistant-empty-title">问工作台里的数据</div>
                  <div className="assistant-quick">
                    {quick.map((question) => (
                      <button
                        key={question}
                        type="button"
                        className="assistant-quick-item"
                        onClick={() => send(question)}
                      >
                        {question}
                      </button>
                    ))}
                  </div>
                </div>
              ) : (
                messages.map((item, index) => {
                  const isLast = index === messages.length - 1
                  const canAct = item.role === 'assistant' && !item.pending && Boolean(item.content.trim())
                  const fullTime = dayjs(item.created_at).format('YYYY-MM-DD HH:mm:ss')
                  return (
                    <div key={item.id} className={'assistant-msg ' + item.role}>
                      <div className="assistant-msg-bubble">
                        {item.role === 'assistant' ? (
                          item.pending && !item.content ? (
                            <span className="assistant-thinking">
                              {item.tools?.length
                                ? `正在查：${item.tools[item.tools.length - 1]}…`
                                : '正在整理工作台数据…'}
                              <span className="assistant-cursor" aria-hidden="true">
                                ▍
                              </span>
                            </span>
                          ) : (
                            <AssistantMarkdown content={item.content} />
                          )
                        ) : (
                          item.content
                        )}
                      </div>
                      {item.role === 'assistant' && (item.proposals?.length ?? 0) > 0 && (
                        <div className="assistant-proposals">
                          {item.proposals!.map((proposal, proposalIndex) =>
                            proposal.action === 'create_trigger' ? (
                              <TriggerProposalCard
                                key={`${item.id}-${proposalIndex}`}
                                proposal={proposal}
                              />
                            ) : proposal.action === 'register_security' ? (
                              <SecurityRegistrationCard
                                key={`${item.id}-${proposalIndex}`}
                                proposal={proposal}
                              />
                            ) : (
                              <MemoryCorrectionCard
                                key={`${item.id}-${proposalIndex}`}
                                proposal={proposal}
                              />
                            ),
                          )}
                        </div>
                      )}
                      {item.role === 'assistant' && (item.permissionRequests?.length ?? 0) > 0 && (
                        <div className="assistant-proposals">
                          {item.permissionRequests!.map((request) => (
                            <PermissionRequestCard
                              key={`${item.id}-${request.permission}`}
                              request={request}
                              onGranted={
                                isLast && item.id > 0 ? () => void regenerate() : undefined
                              }
                            />
                          ))}
                        </div>
                      )}
                      {item.role === 'assistant' &&
                        !item.pending &&
                        (item.source_items?.length || item.sources.length) > 0 && (
                          <AssistantSources
                            items={item.source_items}
                            sources={item.sources}
                            onNavigate={openSource}
                          />
                        )}
                      {canAct && (
                        <div className="assistant-msg-actions">
                          <button
                            type="button"
                            className={
                              'assistant-msg-action' + (copiedId === item.id ? ' done' : '')
                            }
                            onClick={() => void copyMessage(item.id, item.content)}
                          >
                            {copiedId === item.id ? '已复制' : '复制'}
                          </button>
                          {isLast && item.id > 0 ? (
                            <button
                              type="button"
                              className="assistant-msg-action"
                              disabled={streaming}
                              title="重新回答这一条，覆盖原回答"
                              onClick={() => void regenerate()}
                            >
                              重新生成
                            </button>
                          ) : null}
                          {item.id > 0 && (
                            <>
                              {candidateIds[item.id] ? (
                                <span className="assistant-msg-action done">
                                  已记候选 #{candidateIds[item.id]} · 暂不生效
                                </span>
                              ) : (
                                <Popover
                                  open={candidateFor === item.id}
                                  onOpenChange={(next) => {
                                    setCandidateFor(next ? item.id : null)
                                    if (next) {
                                      setMemoryFor(null)
                                      setCandidateText(priorQuestion(index).slice(0, 300))
                                    }
                                  }}
                                  trigger="click"
                                  placement="bottomLeft"
                                  rootClassName="assistant-pop"
                                  content={
                                    <NoteForm
                                      text={candidateText}
                                      saving={candidateSaving}
                                      placeholder="写一句要记进框架的话"
                                      saveLabel="保存候选"
                                      onChange={setCandidateText}
                                      onSave={() => void saveCandidate(item.id)}
                                      onCancel={() => setCandidateFor(null)}
                                    />
                                  }
                                >
                                  <button type="button" className="assistant-msg-action">
                                    记进框架
                                  </button>
                                </Popover>
                              )}
                              {memorySaved[item.id] ? (
                                <span className="assistant-msg-action done">已记进记忆</span>
                              ) : (
                                <Popover
                                  open={memoryFor === item.id}
                                  onOpenChange={(next) => {
                                    setMemoryFor(next ? item.id : null)
                                    if (next) {
                                      setCandidateFor(null)
                                      setMemoryText(priorQuestion(index).slice(0, 500))
                                    }
                                  }}
                                  trigger="click"
                                  placement="bottomLeft"
                                  rootClassName="assistant-pop"
                                  content={
                                    <NoteForm
                                      text={memoryText}
                                      saving={memorySaving}
                                      placeholder="写一句要记进记忆的话"
                                      saveLabel="记进记忆"
                                      maxLength={500}
                                      onChange={setMemoryText}
                                      onSave={() => void saveMemory(item.id)}
                                      onCancel={() => setMemoryFor(null)}
                                    />
                                  }
                                >
                                  <button type="button" className="assistant-msg-action">
                                    记进记忆
                                  </button>
                                </Popover>
                              )}
                            </>
                          )}
                        </div>
                      )}
                      <div className="assistant-msg-time" title={fullTime}>
                        {dayjs(item.created_at).format('HH:mm')}
                      </div>
                    </div>
                  )
                })
              )}
              {followups.length > 0 && (
                <div className="assistant-followups" aria-label="追问建议">
                  {followups.map((question) => (
                    <button
                      key={question}
                      type="button"
                      className="assistant-followup"
                      disabled={streaming}
                      onClick={() => send(question)}
                    >
                      {question}
                    </button>
                  ))}
                </div>
              )}
            </div>
            {showJump && (
              <button type="button" className="assistant-jump" onClick={jumpToBottom}>
                ↓ 回到底部
              </button>
            )}
          </div>
          <div className="assistant-composer">
            {error && (
              <div className="assistant-error">
                <span>{error}</span>
                <div className="assistant-error-actions">
                  {retryable && !streaming ? (
                    <button type="button" className="assistant-error-retry" onClick={retry}>
                      重试
                    </button>
                  ) : null}
                  <button
                    type="button"
                    className="assistant-error-close"
                    onClick={() => {
                      setError('')
                      setRetryable(false)
                    }}
                  >
                    关闭
                  </button>
                </div>
              </div>
            )}
            <Input.TextArea
              value={input}
              onChange={(event) => setInput(event.target.value)}
              placeholder="问工作台里的数据…"
              autoSize={{ minRows: 1, maxRows: 4 }}
              maxLength={2000}
              onKeyDown={(event) => {
                if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
                  event.preventDefault()
                  send()
                }
              }}
            />
            <div className="assistant-composer-foot">
              <span className="assistant-note">默认只读 · 操作需授权 · 不构成投资建议</span>
              {streaming ? (
                <Button onClick={stop}>停止</Button>
              ) : (
                <Button type="primary" onClick={() => send()} disabled={!input.trim()}>
                  发送
                </Button>
              )}
            </div>
          </div>
        </div>
      </Drawer>
    </>
  )
}
