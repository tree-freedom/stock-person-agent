import { useCallback, useEffect, useMemo, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Input, Skeleton, Switch, message } from 'antd'
import { api } from '../api'
import { isOwner, useAuth } from '../auth'
import { date, dateTime } from '../format'
import { StateTag } from '../components/StateTag'
import type { Tone } from '../components/StateTag'
import type {
  ActivityAgent,
  ActivityAutonomy,
  ActivityItem,
  ActivityOutput,
  ActivityOverview,
  AgentTaskItem,
} from '../types'

type FilterKey = 'all' | 'active' | 'quiet' | 'failed' | 'unfit'
type Verdict = 'fit' | 'unfit'

const RANGES: { days: number; label: string }[] = [
  { days: 1, label: '24 小时' },
  { days: 7, label: '7 天' },
]

const FILTERS: { key: FilterKey; label: string }[] = [
  { key: 'all', label: '全部' },
  { key: 'active', label: '有产出' },
  { key: 'quiet', label: '已跳过' },
  { key: 'failed', label: '失败' },
  { key: 'unfit', label: '不符合' },
]

const OUTCOME_TAG: Record<string, { label: string; tone: Tone }> = {
  active: { label: '有产出', tone: 'ok' },
  failed: { label: '失败', tone: 'bad' },
  running: { label: '运行中', tone: 'warn' },
  cancelled: { label: '已暂停', tone: 'neutral' },
  quiet: { label: '已跳过', tone: 'neutral' },
}

const AGENT_TONE: Record<string, Tone> = {
  ok: 'ok',
  stale: 'warn',
  failed: 'bad',
  running: 'warn',
  no_key: 'neutral',
  never: 'neutral',
}

const KERNEL_TONE: Record<string, Tone> = {
  ok: 'ok',
  paused: 'neutral',
  running: 'warn',
  failed: 'bad',
  no_key: 'neutral',
}

function clockText(value: string): string {
  const text = dateTime(value)
  return text.length >= 16 ? text.slice(11, 16) : text
}

export default function ActivityPage() {
  return <ActivityView />
}

function ActivityView() {
  const navigate = useNavigate()
  const { me } = useAuth()
  const owner = isOwner(me)
  const [days, setDays] = useState(7)
  const [includeQuiet, setIncludeQuiet] = useState(false)
  const [filter, setFilter] = useState<FilterKey>('all')
  const [data, setData] = useState<ActivityOverview | null>(null)
  const [loading, setLoading] = useState(true)
  const [expanded, setExpanded] = useState<Set<number>>(() => new Set())
  const [notes, setNotes] = useState<Record<number, string>>({})
  const [busyId, setBusyId] = useState<number | null>(null)
  const [kernelBusy, setKernelBusy] = useState(false)

  useEffect(() => {
    let alive = true
    setLoading(true)
    api
      .agentActivity(days, includeQuiet)
      .then((res) => {
        if (alive) setData(res)
      })
      .catch((error: unknown) => {
        if (alive) message.error(error instanceof Error ? error.message : '加载失败')
      })
      .finally(() => {
        if (alive) setLoading(false)
      })
    return () => {
      alive = false
    }
  }, [days, includeQuiet])

  const toggleQuiet = (checked: boolean) => {
    setIncludeQuiet(checked)
    if (!checked && filter === 'quiet') setFilter('all')
  }

  const pickFilter = (key: FilterKey) => {
    setFilter(key)
    if ((key === 'quiet' || key === 'unfit') && !includeQuiet) setIncludeQuiet(true)
  }

  const toggleRow = useCallback((id: number) => {
    setExpanded((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }, [])

  const submitFeedback = useCallback(
    async (item: ActivityItem, verdict: Verdict) => {
      const note = verdict === 'fit' ? '' : (notes[item.id] ?? item.feedback?.note ?? '')
      setBusyId(item.id)
      try {
        const saved = await api.activityFeedback(item.id, verdict, note)
        setNotes((prev) => ({ ...prev, [item.id]: saved.note }))
        setData((prev) => {
          if (!prev) return prev
          const current = prev.items.find((row) => row.id === item.id)
          const before = current?.feedback?.verdict ?? ''
          const summary = { ...prev.summary }
          if (before === 'fit') summary.fit = Math.max(0, summary.fit - 1)
          if (before === 'unfit') summary.unfit = Math.max(0, summary.unfit - 1)
          if (saved.verdict === 'fit') summary.fit += 1
          if (saved.verdict === 'unfit') summary.unfit += 1
          return {
            ...prev,
            summary,
            items: prev.items.map((row) => (row.id === item.id ? { ...row, feedback: saved } : row)),
          }
        })
        message.success(saved.note ? '已记录并保存备注' : '已记录')
      } catch (error) {
        message.error(error instanceof Error ? error.message : '保存失败')
      } finally {
        setBusyId(null)
      }
    },
    [notes],
  )

  const markVerdict = (item: ActivityItem, verdict: Verdict) => {
    if (verdict === 'unfit') {
      setExpanded((prev) => (prev.has(item.id) ? prev : new Set(prev).add(item.id)))
    }
    void submitFeedback(item, verdict)
  }

  const toggleKernel = useCallback(async (enabled: boolean) => {
    setKernelBusy(true)
    try {
      const next = await api.agentKernelToggle(enabled)
      setData((prev) => (prev ? { ...prev, autonomy: next } : prev))
      message.success(enabled ? '已恢复常驻' : '已暂停常驻')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '操作失败')
    } finally {
      setKernelBusy(false)
    }
  }, [])

  const wakeKernel = useCallback(async () => {
    setKernelBusy(true)
    try {
      const next = await api.agentKernelWake()
      setData((prev) => (prev ? { ...prev, autonomy: next } : prev))
      message.success('已唤醒')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '操作失败')
    } finally {
      setKernelBusy(false)
    }
  }, [])

  const items = useMemo(() => {
    if (!data) return []
    return data.items.filter((item) => {
      if (filter === 'active') return item.outcome === 'active'
      if (filter === 'quiet') return item.outcome === 'quiet'
      if (filter === 'failed') return item.outcome === 'failed'
      if (filter === 'unfit') return item.feedback?.verdict === 'unfit'
      return true
    })
  }, [data, filter])

  const groups = useMemo(() => {
    const out: { day: string; items: ActivityItem[] }[] = []
    for (const item of items) {
      const day = date(item.started_at)
      const last = out[out.length - 1]
      if (last && last.day === day) last.items.push(item)
      else out.push({ day, items: [item] })
    }
    return out
  }, [items])

  const counts = useMemo<Record<FilterKey, number>>(() => {
    const summary = data?.summary
    return {
      all: summary?.total ?? 0,
      active: summary?.active ?? 0,
      quiet: summary?.quiet ?? 0,
      failed: summary?.failed ?? 0,
      unfit: summary?.unfit ?? 0,
    }
  }, [data])

  return (
    <div className="activity-page">
      <div className="activity-head">
        <div className="activity-title">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <path d="M3 12h4l2.5-6 4 12 2.5-6h5" />
          </svg>
          <strong>智能体活动</strong>
        </div>
        <span className="activity-updated">
          {data ? `更新于 ${dateTime(data.generated_at)}` : ''}
        </span>
      </div>

      {loading && !data ? (
        <Skeleton active paragraph={{ rows: 8 }} />
      ) : data ? (
        <>
          <div className="activity-toolbar">
            <div className="activity-range" role="group" aria-label="时间范围">
              {RANGES.map((item) => (
                <button
                  key={item.days}
                  type="button"
                  className={days === item.days ? 'on' : ''}
                  onClick={() => setDays(item.days)}
                >
                  {item.label}
                </button>
              ))}
            </div>
            <label className="activity-quiet-switch">
              <Switch size="small" checked={includeQuiet} onChange={toggleQuiet} />
              <span>显示静默</span>
            </label>
            <div className="activity-chips">
              {FILTERS.map((item) => (
                <button
                  key={item.key}
                  type="button"
                  className={'activity-chip' + (filter === item.key ? ' on' : '')}
                  onClick={() => pickFilter(item.key)}
                >
                  {item.label}
                  <b>{counts[item.key]}</b>
                </button>
              ))}
            </div>
          </div>

          {owner ? (
            <KernelPanel
              autonomy={data.autonomy}
              busy={kernelBusy}
              onToggle={toggleKernel}
              onWake={wakeKernel}
            />
          ) : null}

          <section className="activity-panel">
            <div className="activity-panel-head">
              <strong>节奏</strong>
              <span>{`近 ${data.days} 天`}</span>
            </div>
            <div className="activity-agents">
              {data.agents.map((agent) => (
                <AgentRow key={agent.key} agent={agent} />
              ))}
            </div>
          </section>

          <section className="activity-panel">
            <div className="activity-panel-head">
              <strong>时间线</strong>
              <span>
                {`${data.summary.total} 轮 · 有产出 ${data.summary.active} · 静默 ${data.summary.quiet} · 失败 ${data.summary.failed} · 手动 ${data.summary.manual}`}
              </span>
            </div>
            {groups.length === 0 ? (
              <div className="activity-empty">没有符合条件的轮次</div>
            ) : (
              <div className="activity-timeline">
                {groups.map((group) => (
                  <div key={group.day} className="activity-day">
                    <div className="activity-day-head">
                      <strong>{group.day}</strong>
                      <span>{`${group.items.length} 条`}</span>
                    </div>
                    <div className="activity-list">
                      {group.items.map((item) => (
                        <ActivityRow
                          key={item.id}
                          item={item}
                          expanded={expanded.has(item.id)}
                          busy={busyId === item.id}
                          note={notes[item.id] ?? item.feedback?.note ?? ''}
                          onToggle={() => toggleRow(item.id)}
                          onNote={(value) => setNotes((prev) => ({ ...prev, [item.id]: value }))}
                          onVerdict={(verdict) => markVerdict(item, verdict)}
                          onOpen={(output) => navigate(output.href)}
                        />
                      ))}
                    </div>
                  </div>
                ))}
              </div>
            )}
            {data.truncated ? (
              <div className="activity-empty">只显示最近 300 条</div>
            ) : null}
          </section>
        </>
      ) : null}
    </div>
  )
}

function KernelPanel({
  autonomy,
  busy,
  onToggle,
  onWake,
}: {
  autonomy: ActivityAutonomy
  busy: boolean
  onToggle: (enabled: boolean) => void
  onWake: () => void
}) {
  return (
    <section className="activity-panel activity-kernel">
      <div className="activity-panel-head">
        <strong>自主运行</strong>
        <span>{`今日醒来 ${autonomy.today_wakes}/${autonomy.max_wakes_per_day}`}</span>
      </div>
      <div className="activity-kernel-bar">
        <div className="activity-kernel-status">
          <StateTag tone={KERNEL_TONE[autonomy.status] ?? 'neutral'}>
            {autonomy.status_label}
          </StateTag>
          <span>
            {autonomy.next_wake_at ? `下次醒来 ${dateTime(autonomy.next_wake_at)}` : '还没排下次醒来'}
          </span>
          <span>
            {autonomy.last_wake_at ? `上次醒来 ${dateTime(autonomy.last_wake_at)}` : '还没醒来过'}
          </span>
        </div>
        <div className="activity-kernel-actions">
          <label className="activity-quiet-switch">
            <Switch
              size="small"
              checked={autonomy.enabled}
              loading={busy}
              onChange={onToggle}
            />
            <span>常驻</span>
          </label>
          <button
            type="button"
            className="activity-fb"
            disabled={busy || !autonomy.enabled}
            onClick={onWake}
          >
            立即唤醒
          </button>
        </div>
      </div>
      {autonomy.tasks.length > 0 ? (
        <div className="activity-kernel-tasks">
          {autonomy.tasks.map((task) => (
            <KernelTaskRow key={task.id} task={task} />
          ))}
        </div>
      ) : (
        <div className="activity-empty">没有排队的任务</div>
      )}
    </section>
  )
}

function KernelTaskRow({ task }: { task: AgentTaskItem }) {
  return (
    <div className="activity-kernel-task">
      <span className="activity-kind">{task.kind_label}</span>
      <strong>{task.title}</strong>
      <span className="activity-kernel-reason">{task.reason}</span>
      <StateTag tone={task.status === 'running' ? 'warn' : 'neutral'}>
        {task.status_label}
      </StateTag>
    </div>
  )
}

function AgentRow({ agent }: { agent: ActivityAgent }) {
  return (
    <div className="activity-agent">
      <div className="activity-agent-main">
        <div className="activity-agent-title">
          <strong>{agent.label}</strong>
          <span className="activity-agent-cadence">{agent.cadence}</span>
        </div>
        <div className="activity-agent-meta">
          <span>{agent.last_run_at ? `上次 ${dateTime(agent.last_run_at)}` : '还没跑过'}</span>
          {agent.last_active_at ? <span>{`上次有产出 ${dateTime(agent.last_active_at)}`}</span> : null}
        </div>
      </div>
      <div className="activity-agent-stats">
        <span><b>{agent.recent_active}</b>有产出</span>
        <span><b>{agent.recent_quiet}</b>静默</span>
        <span><b>{agent.recent_failed}</b>失败</span>
        <span><b>{agent.recent_total}</b>共</span>
      </div>
      <StateTag tone={AGENT_TONE[agent.status] ?? 'neutral'}>{agent.status_label}</StateTag>
    </div>
  )
}

function ActivityRow({
  item,
  expanded,
  busy,
  note,
  onToggle,
  onNote,
  onVerdict,
  onOpen,
}: {
  item: ActivityItem
  expanded: boolean
  busy: boolean
  note: string
  onToggle: () => void
  onNote: (value: string) => void
  onVerdict: (verdict: Verdict) => void
  onOpen: (output: ActivityOutput) => void
}) {
  const tag = OUTCOME_TAG[item.outcome] ?? { label: item.outcome, tone: 'neutral' as Tone }
  const verdict = item.feedback?.verdict ?? ''
  return (
    <div className={'activity-row' + (expanded ? ' open' : '') + (item.outcome === 'quiet' ? ' quiet' : '')}>
      <button type="button" className="activity-row-head" onClick={onToggle} aria-expanded={expanded}>
        <time className="activity-time" dateTime={item.started_at}>{clockText(item.started_at)}</time>
        <span className="activity-kind">{item.kind_label}</span>
        {item.trigger === 'manual' ? <span className="activity-manual">手动</span> : null}
        <span className="activity-row-title">{item.title === item.kind_label ? '' : item.title}</span>
        {item.outcome === 'active' && item.output_count > 0 ? (
          <span className="activity-count">{`${item.output_count} 项产出`}</span>
        ) : null}
        {verdict === 'fit' ? <span className="activity-verdict fit">符合</span> : null}
        {verdict === 'unfit' ? <span className="activity-verdict unfit">不符合</span> : null}
        <StateTag tone={tag.tone}>{tag.label}</StateTag>
        <svg className="activity-caret" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <path d={expanded ? 'M4 10l4-4 4 4' : 'M4 6l4 4 4-4'} />
        </svg>
      </button>
      {expanded ? (
        <div className="activity-detail">
          {item.detail ? <div className="activity-detail-text">{item.detail}</div> : null}
          {item.outputs.length > 0 ? (
            <div className="activity-outputs">
              {item.outputs.map((output, index) => (
                <button
                  key={`${output.type}-${output.id}-${index}`}
                  type="button"
                  className="activity-output"
                  onClick={() => onOpen(output)}
                >
                  <span>{output.label}</span>
                  <b>{output.title}</b>
                </button>
              ))}
              {item.output_count > item.outputs.length ? (
                <span className="activity-output-more">{`+${item.output_count - item.outputs.length}`}</span>
              ) : null}
            </div>
          ) : null}
          <div className="activity-feedback">
            <button
              type="button"
              className={'activity-fb' + (verdict === 'fit' ? ' on fit' : '')}
              disabled={busy}
              onClick={() => onVerdict('fit')}
            >
              符合预期
            </button>
            <button
              type="button"
              className={'activity-fb' + (verdict === 'unfit' ? ' on unfit' : '')}
              disabled={busy}
              onClick={() => onVerdict('unfit')}
            >
              不符合
            </button>
            {verdict === 'unfit' ? (
              <div className="activity-note">
                <Input
                  size="small"
                  value={note}
                  maxLength={200}
                  placeholder="备注"
                  onChange={(event) => onNote(event.target.value)}
                  onPressEnter={() => onVerdict('unfit')}
                />
                <button type="button" className="activity-fb" disabled={busy} onClick={() => onVerdict('unfit')}>
                  保存备注
                </button>
              </div>
            ) : null}
          </div>
        </div>
      ) : null}
    </div>
  )
}
