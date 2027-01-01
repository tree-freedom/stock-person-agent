import { useCallback, useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Pagination, Skeleton, message } from 'antd'
import { api } from '../api'
import { alertHeadline, dateTime, normalizePct, pct } from '../format'
import type {
  AlertItem,
  BlockerItem,
  DailyScreenOverview,
  PendingSignal,
  PlanItem,
  PositionItem,
  ResearchProject,
  TodayFeedItem,
  TriggerEventItem,
  TriggerItem,
} from '../types'
import RecordTradeModal from '../components/RecordTradeModal'
import TriggerModal from '../components/TriggerModal'
import FeedbackModal, { type FeedbackReasonOption } from '../components/FeedbackModal'
import { REASONS as CANDIDATE_REASONS } from '../components/CorrectionModal'
import { AlertTag } from '../components/Common'
import ModelSetupNotice from '../components/ModelSetupNotice'
import { StateTag, type Tone } from '../components/StateTag'

/** 正文是后端写好的事实清单，一行一条：去掉 markdown 的「- 」，空行不要。 */
function factLines(body: string): string[] {
  return body
    .split('\n')
    .map((line) => line.replace(/^[-\s]+/, '').trim())
    // 「触发」那行和卡片上的大字重复，去掉
    .filter((line) => line && !line.startsWith('触发：'))
}

function money(value: number) {
  return (value / 1e4).toFixed(1) + ' 万'
}

/** 重要公告按公司合并，一页 10 家；超过 10 家才在卡片里翻页。 */
const ALERT_PAGE = 10

/** 今天页「每日筛选」一行摘要：按市场列各规则最新条数，单行省略不溢出。 */
function dailyScreenSummary(overview: DailyScreenOverview): string {
  const parts: string[] = []
  for (const market of ['A', 'HK'] as const) {
    const chunks: string[] = []
    for (const rule of overview.rules ?? []) {
      if (!rule.markets.includes(market)) continue
      const count = overview.counts?.[rule.key]?.[market] ?? 0
      chunks.push(`${rule.short} ${count}`)
    }
    if (chunks.length) parts.push(`${market === 'A' ? 'A 股' : '港股'} ` + chunks.join(' / '))
  }
  return parts.join('；')
}

interface TaskRow {
  key: string
  id: number
  security_id: number
  name: string
  symbol: string
  fact: string
  /** 一句话说清为什么提醒你；有值时放在卡片正文最前面。 */
  why?: string
  lines: string[]
  /** 研报类到价提醒的长依据，收进折叠区，不在正文整段铺开。 */
  more?: { basis: string; invalidation: string }
  ackLabel: string
  ack: (() => Promise<void>) | null
  reject?: () => void
}

interface ActionGroup {
  security_id: number
  name: string
  symbol: string
  tasks: TaskRow[]
}

interface NoticeRow {
  alert: AlertItem
  fact: string
}

interface NoticeGroup {
  security_id: number
  name: string
  symbol: string
  rows: NoticeRow[]
}

/** 同一只票的多条待处理事项（到价 / 判断点 / 估值）合到一张公司卡。 */
function groupActionTasks(tasks: TaskRow[]): ActionGroup[] {
  const groups: ActionGroup[] = []
  const index = new Map<number, ActionGroup>()
  for (const task of tasks) {
    let group = index.get(task.security_id)
    if (!group) {
      group = { security_id: task.security_id, name: task.name, symbol: task.symbol, tasks: [] }
      index.set(task.security_id, group)
      groups.push(group)
    }
    group.tasks.push(task)
  }
  return groups
}

/** 公告按公司合并：同一公司的多条公告收成一行，展开后仍能看到每一条（不合并标题）。 */
function groupNotices(alerts: AlertItem[]): NoticeGroup[] {
  const groups: NoticeGroup[] = []
  const index = new Map<number, NoticeGroup>()
  for (const item of alerts) {
    let group = index.get(item.security_id)
    if (!group) {
      group = {
        security_id: item.security_id,
        name: item.security_name,
        symbol: item.security_symbol,
        rows: [],
      }
      index.set(item.security_id, group)
      groups.push(group)
    }
    group.rows.push({ alert: item, fact: normalizePct(alertHeadline(item.title)).trim() })
  }
  return groups
}

interface ActionGroupCardProps {
  group: ActionGroup
  busy: string
  onOpen: (securityId: number) => void
  onStudy: (securityId: number) => void
}

/** 卡片正文：先给一句人话理由，再列事实行和折叠起来的研报依据。 */
function TaskDetail({ task }: { task: TaskRow }) {
  return (
    <>
      {task.why ? <div className="today-why">为什么提醒你：{task.why}</div> : null}
      {task.lines.length ? (
        <ul className="todo-lines">
          {task.lines.map((line) => (
            <li key={line}><span>{line}</span></li>
          ))}
        </ul>
      ) : null}
      {task.more ? (
        <details className="todo-more">
          <summary>
            {task.more.basis && task.more.invalidation
              ? '看研报依据与失效条件'
              : task.more.basis
                ? '看研报依据'
                : '看失效条件'}
          </summary>
          <div className="todo-more-body">
            {task.more.basis ? (
              <div className="todo-more-row">
                <span className="todo-more-label">研报依据</span>
                <span>{task.more.basis}</span>
              </div>
            ) : null}
            {task.more.invalidation ? (
              <div className="todo-more-row">
                <span className="todo-more-label">失效条件</span>
                <span>{task.more.invalidation}</span>
              </div>
            ) : null}
          </div>
        </details>
      ) : null}
    </>
  )
}

function ActionGroupCard({ group, busy, onOpen, onStudy }: ActionGroupCardProps) {
  if (group.tasks.length === 1) {
    const task = group.tasks[0]
    return (
      <div className="todo-card todo-single-card">
        <div className="todo-body">
          <div className="todo-head">
            <strong>{task.name}</strong>
            <span className="todo-symbol">{task.symbol}</span>
          </div>
          <div className="todo-fact">{task.fact}</div>
          <TaskDetail task={task} />
        </div>
        <div className="todo-acts">
          {task.ack ? (
            <button
              type="button"
              className="todo-act ghost"
              disabled={busy === task.key}
              onClick={() => void task.ack?.()}
            >
              {task.ackLabel}
            </button>
          ) : null}
          {task.reject ? (
            <button
              type="button"
              className="todo-act ghost"
              disabled={busy === task.key}
              onClick={() => task.reject?.()}
            >
              不用了
            </button>
          ) : null}
          <button
            type="button"
            className="todo-act primary"
            onClick={() => onStudy(task.security_id)}
          >
            深入研究
          </button>
          <button
            type="button"
            className="todo-act ghost"
            onClick={() => onOpen(task.security_id)}
          >
            看个股
          </button>
        </div>
      </div>
    )
  }
  return (
    <div className="todo-card todo-company-card">
      <div className="todo-body">
        <div className="todo-head todo-company-head">
          <div className="todo-company-title">
            <strong>{group.name}</strong>
            <span className="todo-symbol">{group.symbol}</span>
            <span className="todo-head-count">{group.tasks.length} 条</span>
          </div>
          <button
            type="button"
            className="todo-act primary"
            onClick={() => onStudy(group.security_id)}
          >
            深入研究
          </button>
          <button
            type="button"
            className="todo-act ghost"
            onClick={() => onOpen(group.security_id)}
          >
            看个股
          </button>
        </div>
        {group.tasks.map((task) => (
          <div className="todo-event" key={task.key}>
            <div className="todo-event-main">
              <div className="todo-fact">{task.fact}</div>
              <TaskDetail task={task} />
            </div>
            {(task.ack || task.reject) ? (
              <div className="todo-acts todo-event-acts">
                {task.ack ? (
                  <button
                    type="button"
                    className="todo-act ghost"
                    disabled={busy === task.key}
                    onClick={() => void task.ack?.()}
                  >
                    {task.ackLabel}
                  </button>
                ) : null}
                {task.reject ? (
                  <button
                    type="button"
                    className="todo-act ghost"
                    disabled={busy === task.key}
                    onClick={() => task.reject?.()}
                  >
                    不用了
                  </button>
                ) : null}
              </div>
            ) : null}
          </div>
        ))}
      </div>
    </div>
  )
}

interface NoticeGroupCardProps {
  group: NoticeGroup
  expanded: boolean
  busy: string
  onToggle: (securityId: number) => void
  onAck: (ids: number[], key: string, securityId: number, all: boolean) => Promise<void>
  onOpen: (securityId: number) => void
}

function NoticeTitle({
  alert,
  fact,
  className,
}: {
  alert: AlertItem
  fact: string
  className: string
}) {
  if (!alert.source_url) {
    return <span className={className} title={fact}>{fact}</span>
  }
  return (
    <a
      className={className + ' todo-notice-link'}
      href={alert.source_url}
      target="_blank"
      rel="noreferrer"
      title={fact}
    >
      {fact}
    </a>
  )
}

function NoticeGroupCard({
  group,
  expanded,
  busy,
  onToggle,
  onAck,
  onOpen,
}: NoticeGroupCardProps) {
  const open = expanded && group.rows.length > 1
  const latest = group.rows[0]
  const groupKey = 'ng:' + group.security_id
  return (
    <div className="todo-alert-company">
      <div className="todo-card todo-alert">
        <div className="todo-alert-main">
          <strong title={group.name}>{group.name}</strong>
          <span className="todo-symbol">{group.symbol}</span>
          {group.rows.length > 1 ? (
            <button
              type="button"
              className="todo-alert-toggle"
              aria-expanded={open}
              aria-label={open ? '收起公告' : '展开公告'}
              onClick={() => onToggle(group.security_id)}
            >
              {group.rows.length} 条
              <span className="todo-alert-caret" aria-hidden="true">{open ? '▴' : '▾'}</span>
            </button>
          ) : null}
          {!open ? (
            <>
              <AlertTag value={latest.alert.level} />
              <NoticeTitle alert={latest.alert} fact={latest.fact} className="todo-alert-title" />
            </>
          ) : null}
        </div>
        <div className="todo-acts">
          <button
            type="button"
            className="todo-act ghost"
            disabled={busy === groupKey || group.rows.some((row) => busy === 'na:' + row.alert.id)}
            onClick={() => void onAck(group.rows.map((row) => row.alert.id), groupKey, group.security_id, true)}
          >
            {group.rows.length > 1 ? '全部标已处理' : '标已处理'}
          </button>
          <button
            type="button"
            className="todo-act primary"
            onClick={() => onOpen(group.security_id)}
          >
            看个股
          </button>
        </div>
      </div>
      {open ? (
        <div className="todo-alert-items">
          {group.rows.map((row) => {
            const itemKey = 'na:' + row.alert.id
            return (
              <div className="todo-alert-item" key={row.alert.id}>
                <AlertTag value={row.alert.level} />
                <NoticeTitle alert={row.alert} fact={row.fact} className="todo-alert-item-title" />
                <span className="todo-alert-item-date">{dateTime(row.alert.created_at)}</span>
                <button
                  type="button"
                  className="todo-act ghost todo-alert-item-act"
                  disabled={busy === itemKey || busy === groupKey}
                  onClick={() => void onAck([row.alert.id], itemKey, group.security_id, false)}
                >
                  标已处理
                </button>
              </div>
            )
          })}
        </div>
      ) : null}
    </div>
  )
}

type AssistantFocusType = 'today_item' | 'plan' | 'blocker'

interface AssistantOpenDetail {
  type: AssistantFocusType
  id: number
  securityId?: number | null
  label: string
  prompt: string
}

/** 问助理：把条目上下文交给全局助理抽屉，预填问题并带上 type/id。 */
function askAssistant(detail: AssistantOpenDetail) {
  window.dispatchEvent(new CustomEvent<AssistantOpenDetail>('sa-assistant-open', { detail }))
}

const BLOCKER_TONE: Record<string, Tone> = {
  authorization: 'bad',
  operation: 'warn',
  info: 'neutral',
}

const FEED_TONE: Record<string, Tone> = {
  plan: 'neutral',
  blocker: 'warn',
  notice: 'warn',
  valuation: 'neutral',
  checkpoint: 'neutral',
  research: 'warn',
  trigger: 'warn',
  opportunity: 'ok',
}

function securityLabel(item: { security_name: string; security_symbol: string }) {
  return [item.security_name, item.security_symbol].filter(Boolean).join(' ')
}

const BLOCKER_REASONS: FeedbackReasonOption[] = [
  { label: '不用管这个', value: 'ignore' },
  { label: '判断不认同', value: 'disagree' },
  { label: '已有结论', value: 'concluded' },
  { label: '先放放', value: 'later' },
]

const CHECKPOINT_REASONS: FeedbackReasonOption[] = [
  { label: '判断不认同', value: 'disagree' },
  { label: '已有结论', value: 'concluded' },
  { label: '先放放', value: 'later' },
  { label: '不想再提醒这类', value: 'no_more' },
]

const RESEARCH_REASONS: FeedbackReasonOption[] = [
  { label: '已经处理过了', value: 'done' },
  { label: '这条不用管', value: 'ignore' },
  { label: '已有结论', value: 'concluded' },
  { label: '先放放', value: 'later' },
]

const TRIGGER_REASONS: FeedbackReasonOption[] = [
  { label: '已经处理过了', value: 'done' },
  { label: '这条不用管', value: 'ignore' },
  { label: '判断有误', value: 'disagree' },
  { label: '先放放', value: 'later' },
]

const VALUATION_REASONS: FeedbackReasonOption[] = [
  { label: '判断不认同', value: 'disagree' },
  { label: '已有结论', value: 'concluded' },
  { label: '先放放', value: 'later' },
  { label: '不想再提醒这类', value: 'no_more' },
]

const PLAN_REASONS: FeedbackReasonOption[] = [
  { label: '不关心这个计划', value: 'ignore' },
  { label: '判断不认同', value: 'disagree' },
  { label: '已有结论', value: 'concluded' },
  { label: '先放放', value: 'later' },
]

const FEED_REASONS: Record<string, FeedbackReasonOption[]> = {
  opportunity: CANDIDATE_REASONS,
  plan: PLAN_REASONS,
  blocker: BLOCKER_REASONS,
  valuation: VALUATION_REASONS,
  checkpoint: CHECKPOINT_REASONS,
  research: RESEARCH_REASONS,
  trigger: TRIGGER_REASONS,
  notice: [],
}

type FeedbackTargetType = 'today_item' | 'blocker' | 'alert' | 'trigger_event'

interface RejectTarget {
  type: FeedbackTargetType
  id: number
  label: string
  title: string
  reasons: FeedbackReasonOption[]
  remove: () => void
}

interface BlockerCardProps {
  blocker: BlockerItem
  busy: string
  arkReady: boolean
  onAsk: (blocker: BlockerItem) => void
  onAck: (blocker: BlockerItem) => void
  onReject: (blocker: BlockerItem) => void
  onConfig: () => void
  onOpen: (securityId: number) => void
  onStudy: (securityId: number) => void
}

function BlockerCard({
  blocker,
  busy,
  arkReady,
  onAsk,
  onAck,
  onReject,
  onConfig,
  onOpen,
  onStudy,
}: BlockerCardProps) {
  const working = busy === 'bl:' + blocker.id
  const label = securityLabel(blocker)
  return (
    <div className="todo-card today-blocker-card">
      <div className="todo-body">
        <div className="todo-head">
          <StateTag tone={BLOCKER_TONE[blocker.kind] ?? 'neutral'}>{blocker.kind_label}</StateTag>
          <strong>{blocker.title}</strong>
          {label ? <span className="todo-symbol">{label}</span> : null}
        </div>
        {blocker.detail ? <div className="today-note">{blocker.detail}</div> : null}
        {blocker.action_hint ? <div className="today-hint">{blocker.action_hint}</div> : null}
      </div>
      <div className="todo-acts">
        {blocker.kind === 'authorization' ? (
          <button type="button" className="todo-act primary" onClick={onConfig}>
            去设置
          </button>
        ) : null}
        {blocker.kind !== 'authorization' && arkReady ? (
          <button type="button" className="todo-act primary" onClick={() => onAsk(blocker)}>
            问助理
          </button>
        ) : null}
        <button
          type="button"
          className="todo-act ghost"
          disabled={working}
          onClick={() => onAck(blocker)}
        >
          知道了
        </button>
        <button
          type="button"
          className="todo-act ghost"
          disabled={working}
          onClick={() => onReject(blocker)}
        >
          不用了
        </button>
        {blocker.security_id ? (
          <>
            <button
              type="button"
              className="todo-act primary"
              onClick={() => onStudy(blocker.security_id as number)}
            >
              深入研究
            </button>
            <button
              type="button"
              className="todo-act ghost"
              onClick={() => onOpen(blocker.security_id as number)}
            >
              看个股
            </button>
          </>
        ) : null}
      </div>
    </div>
  )
}

interface TodayFeedCardProps {
  item: TodayFeedItem
  busy: string
  arkReady: boolean
  onAsk: (item: TodayFeedItem) => void
  onAck: (item: TodayFeedItem) => void
  onReject: (item: TodayFeedItem) => void
  onOpen: (securityId: number) => void
  onStudy: (securityId: number) => void
}

function TodayFeedCard({
  item,
  busy,
  arkReady,
  onAsk,
  onAck,
  onReject,
  onOpen,
  onStudy,
}: TodayFeedCardProps) {
  const working = busy === 'fi:' + item.id
  const sourceUrl = typeof item.payload?.source_url === 'string' ? item.payload.source_url : ''
  const label = securityLabel(item)
  return (
    <div className="todo-card today-feed-card">
      <div className="todo-body">
        <div className="todo-head">
          <StateTag tone={FEED_TONE[item.kind] ?? 'neutral'}>{item.kind_label}</StateTag>
          <strong className="today-feed-title">
            {sourceUrl ? (
              <a className="todo-notice-link" href={sourceUrl} target="_blank" rel="noreferrer">
                {item.title}
              </a>
            ) : (
              item.title
            )}
          </strong>
          {label ? <span className="todo-symbol">{label}</span> : null}
        </div>
        {item.why ? <div className="today-why">为什么推给你：{item.why}</div> : null}
      </div>
      <div className="todo-acts">
        {arkReady ? (
          <button type="button" className="todo-act primary" onClick={() => onAsk(item)}>
            问助理
          </button>
        ) : null}
        {item.security_id ? (
          <>
            <button
              type="button"
              className="todo-act primary"
              onClick={() => onStudy(item.security_id as number)}
            >
              深入研究
            </button>
            <button
              type="button"
              className="todo-act ghost"
              onClick={() => onOpen(item.security_id as number)}
            >
              看个股
            </button>
          </>
        ) : null}
        <button
          type="button"
          className="todo-act ghost"
          disabled={working}
          onClick={() => onAck(item)}
        >
          知道了
        </button>
        {item.kind !== 'notice' ? (
          <button
            type="button"
            className="todo-act ghost"
            disabled={working}
            onClick={() => onReject(item)}
          >
            不用了
          </button>
        ) : null}
      </div>
    </div>
  )
}

/**
 * 今天：我的盯盘台。
 *
 * 顶部是智能体按记忆挑出来的今日推荐与待处理阻碍，下面是到价提醒、判断点、估值信号，以及 critical / important 公告。
 * 处理完一条就从列表消失，待办的意义是「清空」；全部公告在「自选资讯」。
 * 右侧是我的持仓、自选摘要与当前计划；每条推荐 / 阻碍 / 计划都能带进 AI 助理继续问。
 */
export default function TodoPage() {
  const navigate = useNavigate()
  const [signals, setSignals] = useState<PendingSignal[]>([])
  const [checkpoints, setCheckpoints] = useState<AlertItem[]>([])
  const [researchAlerts, setResearchAlerts] = useState<AlertItem[]>([])
  const [alerts, setAlerts] = useState<AlertItem[]>([])
  const [events, setEvents] = useState<TriggerEventItem[]>([])
  const [triggers, setTriggers] = useState<TriggerItem[]>([])
  const [watchCount, setWatchCount] = useState(0)
  const [positions, setPositions] = useState<PositionItem[]>([])
  const [plans, setPlans] = useState<PlanItem[]>([])
  const [blockers, setBlockers] = useState<BlockerItem[]>([])
  const [todayItems, setTodayItems] = useState<TodayFeedItem[]>([])
  const [todayDate, setTodayDate] = useState('')
  const [researchProjects, setResearchProjects] = useState<ResearchProject[]>([])
  const [dailyScreen, setDailyScreen] = useState<DailyScreenOverview | null>(null)
  const [arkReady, setArkReady] = useState(false)
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState('')
  const [recording, setRecording] = useState(false)
  const [triggerOpen, setTriggerOpen] = useState(false)
  const [alertPage, setAlertPage] = useState(1)
  const [expandedAlerts, setExpandedAlerts] = useState<number[]>([])
  const [rejectTarget, setRejectTarget] = useState<RejectTarget | null>(null)
  const [lastFeedback, setLastFeedback] = useState<{
    id: number
    label: string
    action: 'handled' | 'dismissed'
  } | null>(null)

  const load = useCallback(async () => {
    try {
      const [pending, dash, pos] = await Promise.all([
        api.signalsPending(),
        api.dashboard(),
        api.positions(),
      ])
      setSignals(pending.items)
      setCheckpoints(dash.alerts.filter((row) => row.kind === 'checkpoint' && !row.handled))
      setResearchAlerts(dash.alerts.filter((row) => row.kind === 'research' && !row.handled))
      setAlerts(
        dash.alerts.filter(
          (row) =>
            row.kind === 'notice' &&
            !row.handled &&
            (row.level === 'critical' || row.level === 'important'),
        ),
      )
      setEvents(dash.trigger_events)
      setTriggers(dash.triggers)
      setWatchCount(dash.watchlist.length)
      setPositions(pos.items)
      setPlans(dash.plans ?? [])
      setBlockers(dash.blockers ?? [])
      setTodayItems(dash.today_items ?? [])
      setTodayDate(dash.today_date ?? '')
      setResearchProjects(dash.research_projects ?? [])
      setDailyScreen(dash.daily_screen ?? null)
      setArkReady(Boolean(dash.status?.ark_configured))
    } catch (error) {
      message.error(error instanceof Error ? error.message : '加载失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { void load() }, [load])

  const rememberFeedback = (id: number, label: string, action: 'handled' | 'dismissed') => {
    setLastFeedback({ id, label, action })
  }

  /** 这次不动：标为已处理，这条就从今天消失。 */
  const ackSignal = async (item: PendingSignal) => {
    const key = 'v:' + item.id
    setBusy(key)
    try {
      const result = await api.todoFeedback({
        target_type: 'alert',
        target_id: item.id,
        action: 'handled',
      })
      setSignals((prev) => prev.filter((row) => row.id !== item.id))
      rememberFeedback(result.id, item.name || item.title, 'handled')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '标记失败')
    } finally {
      setBusy('')
    }
  }

  /** 重要公告处理过了：标已处理，从今天消失；按公司合并时可一次处理同一公司的全部公告。 */
  const ackAlerts = async (ids: number[], key: string, securityId: number, all: boolean) => {
    if (!ids.length) return
    setBusy(key)
    const done: number[] = []
    try {
      for (const id of ids) {
        await api.alertHandled(id, true)
        done.push(id)
      }
    } catch (error) {
      message.error(error instanceof Error ? error.message : '标记失败')
    } finally {
      if (done.length) {
        const finished = new Set(done)
        const remaining = alerts.filter(
          (row) => row.security_id === securityId && !finished.has(row.id),
        ).length
        setAlerts((prev) => prev.filter((row) => !finished.has(row.id)))
        // 全处理完或只剩一条（自动折叠）时清掉展开状态，避免以后新来公告又自动展开
        if ((all && done.length === ids.length) || remaining <= 1) {
          setExpandedAlerts((prev) => prev.filter((id) => id !== securityId))
        }
      }
      setBusy('')
    }
  }

  /** 判断点提醒看过了：标为已处理，从今天消失。 */
  const ackCheckpoint = async (item: AlertItem) => {
    const key = 'c:' + item.id
    setBusy(key)
    try {
      const result = await api.todoFeedback({
        target_type: 'alert',
        target_id: item.id,
        action: 'handled',
      })
      setCheckpoints((prev) => prev.filter((row) => row.id !== item.id))
      rememberFeedback(result.id, item.security_name || item.title, 'handled')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '标记失败')
    } finally {
      setBusy('')
    }
  }

  /** 研究复核提醒看过了：标为已处理，从今天消失。 */
  const ackResearch = async (item: AlertItem) => {
    const key = 'r:' + item.id
    setBusy(key)
    try {
      const result = await api.todoFeedback({
        target_type: 'alert',
        target_id: item.id,
        action: 'handled',
      })
      setResearchAlerts((prev) => prev.filter((row) => row.id !== item.id))
      rememberFeedback(result.id, item.security_name || item.title, 'handled')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '标记失败')
    } finally {
      setBusy('')
    }
  }

  /** 到价提醒处理过了：标为已处理，从今天消失。 */
  const ackEvent = async (item: TriggerEventItem) => {
    const key = 't:' + item.id
    setBusy(key)
    try {
      const result = await api.todoFeedback({
        target_type: 'trigger_event',
        target_id: item.id,
        action: 'handled',
      })
      setEvents((prev) => prev.filter((row) => row.id !== item.id))
      rememberFeedback(result.id, item.security_name || item.title, 'handled')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '标记失败')
    } finally {
      setBusy('')
    }
  }

  /** 阻碍知道了：标为已处理，从待办里收起。 */
  const ackBlocker = async (item: BlockerItem) => {
    const key = 'bl:' + item.id
    setBusy(key)
    try {
      const result = await api.todoFeedback({
        target_type: 'blocker',
        target_id: item.id,
        action: 'handled',
      })
      setBlockers((prev) => prev.filter((row) => row.id !== item.id))
      rememberFeedback(result.id, item.security_name || item.title, 'handled')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '操作失败')
    } finally {
      setBusy('')
    }
  }

  /** 今日推荐知道了：今天不再重新推这条。 */
  const ackTodayItem = async (item: TodayFeedItem) => {
    const key = 'fi:' + item.id
    setBusy(key)
    try {
      const result = await api.todoFeedback({
        target_type: 'today_item',
        target_id: item.id,
        action: 'handled',
      })
      setTodayItems((prev) => prev.filter((row) => row.id !== item.id))
      rememberFeedback(result.id, item.security_name || item.title, 'handled')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '操作失败')
    } finally {
      setBusy('')
    }
  }

  const rejectTodayItem = (item: TodayFeedItem) => {
    setRejectTarget({
      type: 'today_item',
      id: item.id,
      label: item.security_name || item.title,
      title: item.title,
      reasons: FEED_REASONS[item.kind] ?? PLAN_REASONS,
      remove: () => setTodayItems((prev) => prev.filter((row) => row.id !== item.id)),
    })
  }

  const rejectBlocker = (item: BlockerItem) => {
    setRejectTarget({
      type: 'blocker',
      id: item.id,
      label: item.security_name || item.title,
      title: item.title,
      reasons: BLOCKER_REASONS,
      remove: () => setBlockers((prev) => prev.filter((row) => row.id !== item.id)),
    })
  }

  const rejectCheckpoint = (item: AlertItem) => {
    setRejectTarget({
      type: 'alert',
      id: item.id,
      label: item.security_name || item.title,
      title: alertHeadline(item.title),
      reasons: CHECKPOINT_REASONS,
      remove: () => setCheckpoints((prev) => prev.filter((row) => row.id !== item.id)),
    })
  }

  const rejectResearch = (item: AlertItem) => {
    setRejectTarget({
      type: 'alert',
      id: item.id,
      label: item.security_name || item.title,
      title: alertHeadline(item.title),
      reasons: RESEARCH_REASONS,
      remove: () => setResearchAlerts((prev) => prev.filter((row) => row.id !== item.id)),
    })
  }

  const rejectSignal = (item: PendingSignal) => {
    setRejectTarget({
      type: 'alert',
      id: item.id,
      label: item.name || item.title,
      title: alertHeadline(item.title),
      reasons: VALUATION_REASONS,
      remove: () => setSignals((prev) => prev.filter((row) => row.id !== item.id)),
    })
  }

  const rejectEvent = (item: TriggerEventItem) => {
    setRejectTarget({
      type: 'trigger_event',
      id: item.id,
      label: item.security_name || item.title,
      title: item.title,
      reasons: TRIGGER_REASONS,
      remove: () => setEvents((prev) => prev.filter((row) => row.id !== item.id)),
    })
  }

  /** 不用了：提交原因/原话（都可空），成功后把卡片移走并留撤销入口。 */
  const submitReject = async (reason: string, text: string) => {
    if (!rejectTarget) return
    const target = rejectTarget
    setBusy('reject')
    try {
      const result = await api.todoFeedback({
        target_type: target.type,
        target_id: target.id,
        action: 'dismissed',
        reason,
        text,
      })
      target.remove()
      rememberFeedback(result.id, target.label, 'dismissed')
    } catch (error) {
      throw error instanceof Error ? error : new Error('操作失败')
    } finally {
      setBusy('')
    }
  }

  const undoLastFeedback = async () => {
    if (!lastFeedback) return
    setBusy('undo')
    try {
      await api.todoFeedbackUndo(lastFeedback.id)
      setLastFeedback(null)
      await load()
      message.success('已撤销')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '撤销失败')
    } finally {
      setBusy('')
    }
  }

  const refreshFeed = async () => {
    setBusy('feed-refresh')
    try {
      const result = await api.refreshTodayFeed()
      setTodayItems(result.items ?? [])
      if (result.skipped === 'no-candidates') message.info('今天没有可推荐的候选')
      else if (result.updated) message.success('今日推荐已更新')
      else message.info('今日推荐没有变化')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '生成今日推荐失败')
    } finally {
      setBusy('')
    }
  }

  const refreshPlans = async () => {
    setBusy('plan-refresh')
    try {
      const result = await api.refreshPlans()
      setPlans(result.plans ?? [])
      setBlockers(result.blockers ?? [])
      if (result.updated) message.success('计划已更新')
      else message.info('计划没有变化')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '生成计划失败')
    } finally {
      setBusy('')
    }
  }

  const askTodayItem = (item: TodayFeedItem) => {
    const label = '今日推荐：' + item.title.slice(0, 22)
    askAssistant({
      type: 'today_item',
      id: item.id,
      securityId: item.security_id,
      label,
      prompt: '这条推荐「' + item.title + '」为什么推给我？接下来该关注什么？',
    })
  }

  const askPlan = (plan: PlanItem) => {
    askAssistant({
      type: 'plan',
      id: plan.id,
      securityId: plan.security_id,
      label: '当前计划：' + plan.title.slice(0, 22),
      prompt: '这个计划「' + plan.title + '」现在到哪一步了？接下来要看什么？',
    })
  }

  const askBlocker = (blocker: BlockerItem) => {
    askAssistant({
      type: 'blocker',
      id: blocker.id,
      securityId: blocker.security_id,
      label: '待处理阻碍：' + blocker.title.slice(0, 22),
      prompt: '这个阻碍「' + blocker.title + '」我该怎么处理？',
    })
  }

  const openSecurity = (securityId: number) => navigate('/security/' + securityId)
  /** 深入研究：进这只票的研究项目页；这一下点击就是批准，进去直接发起资料收集。 */
  const openStudy = (securityId: number) =>
    navigate('/study/' + securityId + '?collect=1&from=deep_research')

  const toggleNoticeGroup = (securityId: number) => {
    setExpandedAlerts((prev) =>
      prev.includes(securityId) ? prev.filter((id) => id !== securityId) : [...prev, securityId],
    )
  }

  if (loading) return <Skeleton active paragraph={{ rows: 6 }} />

  // 到价、判断点排最前，其次估值和重要公告：要动手的事用完整卡片，重要公告按公司合并后放后面
  const actionTasks: TaskRow[] = [
    ...events.map((item) => {
      const trigger = triggers.find((row) => row.id === item.trigger_id)
      const why = normalizePct(item.why || trigger?.why || '')
      const basis = item.note_basis || trigger?.note_basis || ''
      const invalidation = item.note_invalidation || trigger?.note_invalidation || ''
      return {
        key: 't:' + item.id,
        id: item.id,
        security_id: item.security_id,
        name: item.security_name,
        symbol: item.security_symbol,
        fact:
          '现价 ' + item.observed_price.toFixed(2) + ' 触发 ' +
          (item.direction === 'at_or_below' ? '≤ ' : '≥ ') + item.target_price.toFixed(2),
        why,
        // 有人话理由就不再整段铺备注；接口没给 why 时退回显示设价时写的那句话
        lines: why ? [] : trigger && trigger.note ? [trigger.note] : [],
        more: basis || invalidation ? { basis, invalidation } : undefined,
        ackLabel: '知道了',
        ack: () => ackEvent(item),
        reject: () => rejectEvent(item),
      }
    }),
    ...checkpoints.map((item) => ({
      key: 'c:' + item.id,
      id: item.id,
      security_id: item.security_id,
      name: item.security_name,
      symbol: item.security_symbol,
      fact: alertHeadline(item.title),
      lines: factLines(item.body).slice(0, 4),
      ackLabel: '知道了',
      ack: () => ackCheckpoint(item),
      reject: () => rejectCheckpoint(item),
    })),
    ...researchAlerts.map((item) => ({
      key: 'r:' + item.id,
      id: item.id,
      security_id: item.security_id,
      name: item.security_name,
      symbol: item.security_symbol,
      fact: alertHeadline(item.title),
      lines: factLines(item.body).slice(0, 4),
      ackLabel: '知道了',
      ack: () => ackResearch(item),
      reject: () => rejectResearch(item),
    })),
    ...signals.map((item) => {
      const why = normalizePct(item.why || '')
      const lines = factLines(item.body).slice(0, 4).map(normalizePct)
      return {
        key: 'v:' + item.id,
        id: item.id,
        security_id: item.security_id,
        name: item.name,
        symbol: item.symbol,
        fact: normalizePct(alertHeadline(item.title)),
        why,
        // why 里已经说了「你的线」，正文不重复；解析不出 why 时保持原样
        lines: why ? lines.filter((line) => !line.startsWith('你的线')) : lines,
        ackLabel: '这次不动',
        ack: () => ackSignal(item),
        reject: () => rejectSignal(item),
      }
    }),
  ]
  const actionGroups = groupActionTasks(actionTasks)
  const noticeGroups = groupNotices(alerts)
  const taskCount = actionTasks.length + alerts.length + blockers.length
  const researchCount = researchAlerts.length
  const alertPages = Math.max(1, Math.ceil(noticeGroups.length / ALERT_PAGE))
  const alertCurrent = Math.min(alertPage, alertPages)
  const pagedGroups = noticeGroups.slice((alertCurrent - 1) * ALERT_PAGE, alertCurrent * ALERT_PAGE)

  const invested = positions.reduce((sum, item) => sum + (item.invested || 0), 0)
  const snapshot = positions.map((item) => item.as_of || '').filter(Boolean).sort().pop()
  const activeTriggers = triggers.filter((item) => item.status === 'active')
  const nearest = activeTriggers
    .filter((item) => item.distance_pct != null)
    .sort((a, b) => Math.abs(a.distance_pct ?? 0) - Math.abs(b.distance_pct ?? 0))[0]

  const positionSub = positions.length
    ? '投入 ' + money(invested) + (snapshot ? ' · 快照 ' + snapshot : '')
    : '记录交易就开始了'
  const watchSub = nearest
    ? '离提醒价最近 ' + nearest.security_name + ' ' + pct(Math.abs(nearest.distance_pct ?? 0))
    : activeTriggers.length
      ? '生效提醒 ' + activeTriggers.length + ' 条'
      : watchCount
        ? '还没设提醒'
        : '去加一只'

  const breakdown = taskCount
    ? '阻碍 ' + blockers.length + ' · 触发 ' + events.length + ' · 判断点 ' + checkpoints.length + ' · 研究复核 ' + researchCount + ' · 估值 ' + signals.length + ' · 重要公告 ' + alerts.length
    : '都处理完了'

  return (
    <div className="today-page">
      <ModelSetupNotice />
      <div className="today-head">
        <div className="today-title">
          <strong>待办</strong>
          <span className="today-count">{taskCount} 件</span>
          <span className="today-breakdown">{breakdown}</span>
        </div>
        <div className="today-acts">
          <button type="button" className="todo-act ghost" onClick={() => navigate('/discover')}>搜一只</button>
          <button type="button" className="todo-act ghost" onClick={() => setRecording(true)}>记录交易</button>
          <button type="button" className="todo-act ghost" onClick={() => setTriggerOpen(true)}>设提醒</button>
          <button type="button" className="todo-act ghost" onClick={() => navigate('/discover?mode=filter')}>去筛股</button>
        </div>
      </div>

      <button
        type="button"
        className="today-daily-line"
        onClick={() => navigate('/discover?mode=daily')}
      >
        <span className="today-daily-label">每日筛选</span>
        <span className="today-daily-text">
          {dailyScreen && dailyScreen.scan_date
            ? `${dailyScreen.scan_date} · ${dailyScreenSummary(dailyScreen) || '暂无命中'}`
            : '还没有结果（每天 18:15 自动跑）'}
        </span>
        <span className="today-daily-go" aria-hidden="true">
          查看 ›
        </span>
      </button>

      {lastFeedback ? (
        <div className="todo-feedback-bar" role="status">
          <span className="todo-feedback-text">
            {lastFeedback.action === 'dismissed' ? '已记下：不用了「' : '已标为已处理「'}
            {lastFeedback.label}」
          </span>
          <button
            type="button"
            className="today-link"
            disabled={busy === 'undo'}
            onClick={() => void undoLastFeedback()}
          >
            {busy === 'undo' ? '撤销中…' : '撤销'}
          </button>
        </div>
      ) : null}

      <div className="today-layout">
        <div className="today-main">
          <div className="today-feed-group">
            <div className="todo-group-head">
              <span>今日推荐 <b>{todayItems.length}</b> 条{todayDate ? ' · ' + todayDate : ''}</span>
              <button
                type="button"
                className="todo-head-act"
                disabled={busy === 'feed-refresh'}
                onClick={() => void refreshFeed()}
              >
                {busy === 'feed-refresh' ? '整理中…' : '刷新推荐'}
              </button>
            </div>
            {todayItems.map((item) => (
              <TodayFeedCard
                key={item.id}
                item={item}
                busy={busy}
                arkReady={arkReady}
                onAsk={askTodayItem}
                onAck={ackTodayItem}
                onReject={rejectTodayItem}
                onOpen={openSecurity}
                onStudy={openStudy}
              />
            ))}
          </div>

          {blockers.length ? (
            <div className="today-blocker-group">
              <div className="todo-group-head">
                <span>待处理阻碍 <b>{blockers.length}</b></span>
              </div>
              {blockers.map((item) => (
                <BlockerCard
                  key={item.id}
                  blocker={item}
                  busy={busy}
                  arkReady={arkReady}
                  onAsk={askBlocker}
                  onAck={(row) => void ackBlocker(row)}
                  onReject={rejectBlocker}
                  onConfig={() => navigate('/settings?focus=connection-llm')}
                  onOpen={openSecurity}
                  onStudy={openStudy}
                />
              ))}
            </div>
          ) : null}

          {taskCount ? (
            <>
              {actionGroups.map((group) => (
                <ActionGroupCard
                  key={'g:' + group.security_id}
                  group={group}
                  busy={busy}
                  onOpen={openSecurity}
                  onStudy={openStudy}
                />
              ))}
              {noticeGroups.length ? (
                <div className="todo-alert-group">
                  <div className="todo-group-head">
                    <span>重要公告 <b>{noticeGroups.length}</b> 家 · <b>{alerts.length}</b> 条</span>
                    {alertPages > 1 ? (
                      <Pagination
                        simple
                        size="small"
                        current={alertCurrent}
                        pageSize={ALERT_PAGE}
                        total={noticeGroups.length}
                        showSizeChanger={false}
                        onChange={(next) => setAlertPage(next)}
                      />
                    ) : null}
                  </div>
                  {pagedGroups.map((group) => (
                    <NoticeGroupCard
                      key={'ng:' + group.security_id}
                      group={group}
                      expanded={expandedAlerts.includes(group.security_id)}
                      busy={busy}
                      onToggle={toggleNoticeGroup}
                      onAck={ackAlerts}
                      onOpen={openSecurity}
                    />
                  ))}
                </div>
              ) : null}
            </>
          ) : !blockers.length && todayItems.length === 0 ? (
            <div className="today-clear">没有要处理的事</div>
          ) : null}
        </div>

        <aside className="today-side">
          <button
            type="button"
            className="today-block"
            onClick={() => navigate(positions.length ? '/me' : '/me?tab=trades')}
          >
            <span className="today-block-label">持仓</span>
            <span className="today-block-big">{positions.length} 只</span>
            <span className="today-block-sub">{positionSub}</span>
          </button>
          <button
            type="button"
            className="today-block"
            onClick={() => navigate('/me?tab=watchlist')}
          >
            <span className="today-block-label">自选</span>
            <span className="today-block-big">{watchCount} 只</span>
            <span className="today-block-sub">{watchSub}</span>
          </button>
          <div className="today-plan-card">
            <div className="today-plan-head">
              <span className="today-block-label">当前计划 <b>{plans.length}</b></span>
              <button
                type="button"
                className="todo-head-act"
                disabled={busy === 'plan-refresh'}
                onClick={() => void refreshPlans()}
              >
                {busy === 'plan-refresh' ? '整理中…' : '刷新计划'}
              </button>
            </div>
            {plans.length ? (
              <ul className="today-plan-list">
                {plans.map((plan) => (
                  <li key={plan.id} className="today-plan-item">
                    <div className="today-plan-title">
                      <strong>{plan.title}</strong>
                      {plan.security_name ? (
                        <span className="today-plan-symbol">
                          {plan.security_name} {plan.security_symbol}
                        </span>
                      ) : null}
                    </div>
                    {plan.detail || plan.reason ? (
                      <div className="today-plan-detail" title={plan.reason || plan.detail}>
                        {plan.detail || plan.reason}
                      </div>
                    ) : null}
                    {arkReady || plan.security_id ? (
                      <div className="today-plan-acts">
                        {arkReady ? (
                          <button type="button" className="today-link" onClick={() => askPlan(plan)}>
                            问助理
                          </button>
                        ) : null}
                        {plan.security_id ? (
                          <>
                            <button
                              type="button"
                              className="today-link"
                              onClick={() => openStudy(plan.security_id as number)}
                            >
                              深入研究
                            </button>
                            <button
                              type="button"
                              className="today-link"
                              onClick={() => openSecurity(plan.security_id as number)}
                            >
                              看个股
                            </button>
                          </>
                        ) : null}
                      </div>
                    ) : null}
                  </li>
                ))}
              </ul>
            ) : (
              <div className="today-plan-empty">还没有计划</div>
            )}
            <div className="today-research-head">
              <span className="today-block-label">研究项目 <b>{researchProjects.length}</b></span>
            </div>
            {researchProjects.length ? (
              <ul className="today-plan-list today-research-list">
                {researchProjects.slice(0, 5).map((project) => (
                  <li key={project.id} className="today-plan-item">
                    <button
                      type="button"
                      className="today-research-item"
                      onClick={() => navigate('/study/' + project.security_id)}
                    >
                      <span className="today-plan-title">
                        <strong>
                          {project.security?.name || '研究项目'}{' '}
                          {project.security?.code || ''}
                        </strong>
                        <span className="today-plan-symbol">
                          {project.status_label}
                          {' · 复核 '}
                          {project.next_review_date || '未定'}
                          {' · 资料 '}
                          {project.counts?.materials ?? 0}
                        </span>
                      </span>
                    </button>
                  </li>
                ))}
              </ul>
            ) : (
              <div className="today-plan-empty">还没有研究项目</div>
            )}
          </div>
        </aside>
      </div>

      <RecordTradeModal
        open={recording}
        onClose={() => setRecording(false)}
        onSaved={() => void load()}
      />
      <TriggerModal
        open={triggerOpen}
        onClose={() => setTriggerOpen(false)}
        onSaved={() => void load()}
      />
      <FeedbackModal
        open={rejectTarget !== null}
        title={rejectTarget ? '不用了 · ' + rejectTarget.title : ''}
        reasons={rejectTarget?.reasons ?? []}
        onClose={() => setRejectTarget(null)}
        onSubmit={submitReject}
      />
    </div>
  )
}
