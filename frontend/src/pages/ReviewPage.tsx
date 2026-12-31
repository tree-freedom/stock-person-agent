import { useCallback, useEffect, useMemo, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Button, Skeleton, message } from 'antd'
import { api } from '../api'
import { date, pct, signedPct } from '../format'
import type {
  FrameworkInsight,
  PreferenceNote,
  PreferenceProfile,
  ResearchProject,
  SentinelEchoSummary,
  TrainingRuleItem,
  TrainingRulesView,
} from '../types'

/** 「作数」= 这一句我确认过了，七天内不再拿它问第二遍。 */
const ACK_DAYS = 7
const ACK_KEY = 'alphadesk.review.ack'

function readAck(): { key: string; at: number } | null {
  try {
    const raw = localStorage.getItem(ACK_KEY)
    if (!raw) return null
    const saved = JSON.parse(raw) as { key?: unknown; at?: unknown }
    if (typeof saved.key !== 'string' || typeof saved.at !== 'number') return null
    return { key: saved.key, at: saved.at }
  } catch {
    return null
  }
}

function isAcked(key: string): boolean {
  const saved = readAck()
  return !!saved && saved.key === key && Date.now() - saved.at < ACK_DAYS * 86400000
}

function rememberAck(key: string): void {
  try {
    localStorage.setItem(ACK_KEY, JSON.stringify({ key, at: Date.now() }))
  } catch {
    /* 隐私模式写不进去就算了：这次确认过就行，下次再问一遍不伤人 */
  }
}

/** 日期一律 YYYY-MM-DD（本地时区）：后端给的是带时区的 UTC，切字符串会差一天。 */
function rangeText(entry: string, scan: string): string {
  if (!scan) return ''
  if (!entry || entry === scan) return date(scan)
  return `${date(entry)} → ${date(scan)}`
}

function tone(value: number | null | undefined): string {
  if (value === null || value === undefined || value === 0) return ''
  return value > 0 ? 'up' : 'down'
}

/** 最近说过、还生效的那句话：优先原话，没有原话就用理由兜底。 */
function pickNote(profile: PreferenceProfile | null): PreferenceNote | null {
  if (!profile) return null
  return (
    profile.memories.find(
      (note) => note.active && (note.text.trim() || note.reason_label || note.name),
    ) ?? null
  )
}

interface Said {
  key: string
  quote: string
  date: string
  note: PreferenceNote
}

/**
 * 复盘：一屏三行，每周看一次。
 *
 * 上次推的 / 你否掉的 / 你上次说的——第三行的〔改掉〕就是签字：
 * 改的是那句话，下一轮不再按它来。
 */
export default function ReviewPage() {
  const navigate = useNavigate()
  const [echo, setEcho] = useState<SentinelEchoSummary | null>(null)
  const [profile, setProfile] = useState<PreferenceProfile | null>(null)
  const [insight, setInsight] = useState<FrameworkInsight | null>(null)
  const [rules, setRules] = useState<TrainingRulesView | null>(null)
  const [researchProjects, setResearchProjects] = useState<ResearchProject[]>([])
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [drafting, setDrafting] = useState(false)
  const [ruleBusy, setRuleBusy] = useState(false)
  const [draftNote, setDraftNote] = useState('')
  const [ackTick, setAckTick] = useState(0)

  const load = useCallback(async () => {
    try {
      const [echoData, profileData, insightData, ruleData, projectData] = await Promise.all([
        api.sentinelEcho(),
        api.preferencesProfile(),
        api.frameworkInsight(),
        api.trainingRules('real'),
        api.researchProjects(),
      ])
      setEcho(echoData)
      setProfile(profileData)
      setInsight(insightData)
      setRules(ruleData)
      setResearchProjects(projectData.items ?? [])
    } catch (error) {
      message.error(error instanceof Error ? error.message : '加载失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  const note = useMemo(() => pickNote(profile), [profile])

  const said = useMemo<Said | null>(() => {
    if (!note) return null
    const key = `note:${note.id}`
    if (isAcked(key)) return null
    return {
      key,
      quote: note.text.trim() || `${note.name} · ${note.reason_label}`,
      date: date(note.created_at),
      note,
    }
    // ackTick：确认之后要重算第三行，localStorage 本身不会触发重渲染
  }, [note, ackTick])

  const confirmSaid = () => {
    if (!said) return
    rememberAck(said.key)
    setAckTick((tick) => tick + 1)
    message.success('记下了，七天内不再拿这句问你')
  }

  const dropSaid = async () => {
    if (!said) return
    setBusy(true)
    try {
      await api.preferenceNoteActive(said.note.id, false)
      await load()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '改不掉，再试一次')
    } finally {
      setBusy(false)
    }
  }

  const draftRules = async () => {
    if (drafting) return
    setDrafting(true)
    setDraftNote('')
    try {
      const view = await api.trainingDraft('real')
      setRules(view)
      if (!view.generated) message.info('证据还不够，这次没起草出规则')
      else message.success(`起草了 ${view.generated} 条规则草案`)
    } catch (error) {
      const text = error instanceof Error ? error.message : '生成失败'
      setDraftNote(text)
      message.warning(text)
    } finally {
      setDrafting(false)
    }
  }

  const adoptRule = async (rule: TrainingRuleItem) => {
    if (ruleBusy) return
    setRuleBusy(true)
    try {
      const body = await api.trainingAdopt(rule.id)
      if (rule.target === 'preference') message.success('已记进记忆')
      else if (body.rescan?.started) message.success('已改口径，正在重扫找股')
      else if (body.rescan?.queued) message.success('已改口径，重扫已排队')
      else message.success('已改口径')
      await load()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '采纳失败')
    } finally {
      setRuleBusy(false)
    }
  }

  const dismissRule = async (rule: TrainingRuleItem) => {
    if (ruleBusy) return
    setRuleBusy(true)
    try {
      await api.trainingDismiss(rule.id)
      message.success(rule.status === 'adopted' ? '已停用' : '已忽略，下次不再重复提')
      await load()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '操作失败')
    } finally {
      setRuleBusy(false)
    }
  }

  if (loading) return <Skeleton active paragraph={{ rows: 6 }} />

  const pendingRules = rules?.pending ?? []
  const adoptedRules = rules?.adopted ?? []
  const dismissedCount = rules?.dismissed.length ?? 0
  const pushed = echo?.pushed
  const dismissed = echo?.dismissed
  const pushedEmpty = !pushed || pushed.count === 0
  const dismissedEmpty = !dismissed || dismissed.count === 0
  const first = dismissed?.items?.[0]

  return (
    <div className="review-page">
      <section className="review-row">
        <div className="review-kick">
          <span>{`上次推的 · ${pushed?.count ?? 0} 只`}</span>
          <span className="review-date">
            {rangeText(pushed?.entry_date ?? '', echo?.scan_date ?? '')}
          </span>
        </div>
        <div className={`review-big ${pushedEmpty ? '' : tone(pushed?.median_change_pct)}`}>
          {pushedEmpty ? '—' : signedPct(pushed?.median_change_pct)}
        </div>
        <div className="review-sub">
          {pushedEmpty
            ? '还没有推过'
            : `涨 ${pushed?.up ?? 0} · 平 ${pushed?.flat ?? 0} · 跌 ${pushed?.down ?? 0}`}
        </div>
      </section>

      <section className="review-row">
        <div className="review-kick">
          <span>{`你否掉的 · ${dismissed?.count ?? 0} 只`}</span>
          <span className="review-date">
            {rangeText(dismissed?.entry_date ?? '', echo?.scan_date ?? '')}
          </span>
        </div>
        <div
          className={`review-big ${dismissedEmpty ? '' : tone(dismissed?.median_change_pct)}`}
        >
          {dismissedEmpty ? '—' : signedPct(dismissed?.median_change_pct)}
        </div>
        <div className="review-sub">
          {first
            ? first.reason_label
              ? `${first.name} · ${first.reason_label}`
              : first.name
            : '这周没否过票'}
        </div>
      </section>

      <section className="review-row">
        <div className="review-kick">
          <span>你上次说的</span>
          <span className="review-date">{said?.date ?? ''}</span>
        </div>
        {said ? (
          <>
            <div className="review-quote">「{said.quote}」</div>
            <div className="review-acts">
              <button type="button" className="review-act" disabled={busy} onClick={confirmSaid}>
                作数
              </button>
              <button
                type="button"
                className="review-act primary"
                disabled={busy}
                onClick={() => void dropSaid()}
              >
                改掉
              </button>
            </div>
          </>
        ) : (
          <div className="review-quote">{note ? '最近说的都确认过了' : '还没说过什么'}</div>
        )}
      </section>

      <section className="review-row review-projects">
        <div className="review-kick">
          <span>{`研究项目 · ${researchProjects.length} 个`}</span>
        </div>
        {researchProjects.length ? (
          <div className="review-project-list">
            {researchProjects.map((project) => (
              <button
                type="button"
                key={project.id}
                className="review-project"
                onClick={() => navigate('/study/' + project.security_id)}
              >
                <span className="review-project-name">
                  {project.security?.name || '研究项目'}
                  <small>{project.security?.code || ''}</small>
                </span>
                <span className="review-project-meta">
                  {project.status_label} · 资料 {project.counts?.materials ?? 0} · 要盯{' '}
                  {project.counts?.watch_items ?? 0} · 下次复核{' '}
                  {project.next_review_date || '未定'}
                </span>
              </button>
            ))}
          </div>
        ) : (
          <div className="review-quote">还没有研究项目，去「研究」里建一个</div>
        )}
      </section>

      {insight ? (
        <>
          <section className="review-row review-gap">
            <div className="review-kick">
              <span>说的 vs 做的 · 近 {insight.gap.window_days} 天</span>
            </div>
            <div className="review-gap-cols">
              <div className="review-gap-col">
                <div className="review-gap-label">说的</div>
                <div className="review-gap-line">
                  口径 {insight.gap.said.criteria} 条 · 偏好原话 {insight.gap.said.preference_notes} 条 · 训练规则 {insight.gap.said.training_rules} 条
                </div>
              </div>
              <div className="review-gap-col">
                <div className="review-gap-label">做的</div>
                <div className="review-gap-line">
                  交易 {insight.gap.done.trades} 笔（实盘 {insight.gap.done.real} · 模拟 {insight.gap.done.sim}）· 带理由标签 {insight.gap.done.tagged}/{insight.gap.done.judged}
                </div>
                <div className="review-gap-sub">
                  计划持有 {insight.gap.done.horizon_filled}/{insight.gap.done.judged} · 失效条件 {insight.gap.done.invalidation_filled}/{insight.gap.done.judged}
                  {insight.gap.done.closed_count > 0
                    ? ` · 已配对卖出 ${insight.gap.done.closed_count} 笔，持有中位 ${insight.gap.done.median_holding_days ?? '—'} 天`
                    : ''}
                </div>
              </div>
              <div className="review-gap-col">
                <div className="review-gap-label">实盘 · 全部</div>
                {insight.real.trade_count > 0 ? (
                  <>
                    <div className="review-gap-line">
                      交易 {insight.real.trade_count} 笔 · 当前持有 {insight.real.position_count} 只
                    </div>
                    {insight.real.closed_count > 0 ? (
                      <div className="review-gap-sub">
                        已配对卖出 {insight.real.closed_count} 笔 · 平均 {signedPct(insight.real.realized_avg_pct, 2)} · 胜率 {pct(insight.real.realized_win_rate, 1)} · 持有中位 {insight.real.holding_days_median ?? '—'} 天
                      </div>
                    ) : (
                      <div className="review-gap-sub">还没有配对的卖出</div>
                    )}
                  </>
                ) : (
                  <div className="review-gap-sub">还没有实盘交易</div>
                )}
              </div>
            </div>
            {insight.gap.findings.length > 0 ? (
              <ul className="review-gap-findings">
                {insight.gap.findings.map((line) => (
                  <li key={line}>{line}</li>
                ))}
              </ul>
            ) : (
              <div className="review-gap-empty">近 {insight.gap.window_days} 天没发现差距</div>
            )}
          </section>

          <section className="review-row review-metrics">
            <div className="review-kick">
              <span>熟悉度指标 · 近 {insight.window_days} 天</span>
            </div>
            <div className="review-metric-grid">
              {insight.familiarity.map((metric) => (
                <div key={metric.key} className="review-metric">
                  <div className="review-metric-label">{metric.label}</div>
                  <div className="review-metric-rate">
                    {metric.rate == null ? '—' : `${metric.rate.toFixed(1)}%`}
                  </div>
                  <div className="review-metric-detail">{metric.detail}</div>
                </div>
              ))}
            </div>
          </section>
        </>
      ) : null}

      {rules ? (
        <section className="review-row review-real">
          <div className="review-kick">
            <span>实盘 · 复盘助手</span>
            <Button size="small" loading={drafting} onClick={() => void draftRules()}>
              {pendingRules.length ? '重新生成' : '生成草案'}
            </Button>
          </div>
          {draftNote ? (
            <div className="review-real-note">
              {draftNote}
              {draftNote.includes('模型') ? (
                <button type="button" className="sim-link" onClick={() => navigate('/settings')}>
                  去设置
                </button>
              ) : null}
            </div>
          ) : null}
          {pendingRules.length ? (
            <div className="review-real-list">
              {pendingRules.map((item) => (
                <div className="review-real-rule" key={item.id}>
                  <div className="review-real-rule-main">
                    <span className="review-real-rule-text">{item.text}</span>
                    <span className="review-real-rule-meta">
                      {item.target === 'criterion'
                        ? `改口径「${item.criterion_label}」：${item.criterion_value ?? '—'} → ${item.suggested_value ?? '—'}`
                        : '记进记忆'}
                      {item.basis ? ` · ${item.basis}` : ''}
                      {item.evidence?.length ? ` · 依据：${item.evidence.join('；')}` : ''}
                    </span>
                  </div>
                  <div className="review-real-rule-acts">
                    <button type="button" className="my-act primary" disabled={ruleBusy} onClick={() => void adoptRule(item)}>
                      采纳
                    </button>
                    <button type="button" className="my-act" disabled={ruleBusy} onClick={() => void dismissRule(item)}>
                      不要
                    </button>
                  </div>
                </div>
              ))}
            </div>
          ) : (
            <div className="review-real-note">还没有待确认的草案，点「生成草案」让模型看你的实盘统计。</div>
          )}
          {adoptedRules.length ? (
            <div className="review-real-adopted">
              <div className="review-real-subtitle">已确认</div>
              {adoptedRules.map((item) => (
                <div className="review-real-rule" key={item.id}>
                  <div className="review-real-rule-main">
                    <span className="review-real-rule-text">{item.text}</span>
                    <span className="review-real-rule-meta">
                      {item.target === 'criterion'
                        ? `口径「${item.criterion_label}」已改为 ${item.suggested_value ?? '—'}`
                        : '偏好规则 · 已进记忆与初判上下文'}
                    </span>
                  </div>
                  {item.target === 'preference' ? (
                    <div className="review-real-rule-acts">
                      <button type="button" className="my-act" disabled={ruleBusy} onClick={() => void dismissRule(item)}>
                        停用
                      </button>
                    </div>
                  ) : null}
                </div>
              ))}
            </div>
          ) : null}
          {dismissedCount ? (
            <div className="review-real-note">已忽略 / 停用 {dismissedCount} 条（下次不再重复提）</div>
          ) : null}
        </section>
      ) : null}
    </div>
  )
}
