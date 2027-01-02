import { useCallback, useEffect, useState } from 'react'
import { Button, Popconfirm, Spin, Switch, message } from 'antd'
import { api } from '../api'
import { dateTime } from '../format'
import { StateTag, type Tone } from './StateTag'
import type {
  OpportunityMailRun,
  OpportunityMailStatus,
  OpportunityWatchStatus,
} from '../types'

const RUN_META: Record<string, { label: string; tone: Tone }> = {
  degraded_budget_unconfigured: { label: '预算未配置，已降级', tone: 'warn' },
  degraded_budget_exceeded: { label: '超预算，已降级', tone: 'bad' },
  awaiting_pipeline: { label: '待接入模型流水线', tone: 'neutral' },
  no_opportunity: { label: '无可发送条目', tone: 'neutral' },
  degraded_pipeline_failed: { label: '模型流水线失败，已降级', tone: 'bad' },
  sent: { label: '已发送', tone: 'ok' },
  failed: { label: '失败', tone: 'bad' },
  test_sent: { label: '测试邮件已发送', tone: 'ok' },
  test_failed: { label: '测试邮件失败', tone: 'bad' },
}

const BUDGET_META: Record<string, { label: string; tone: Tone }> = {
  ok: { label: '预算内', tone: 'ok' },
  unconfigured: { label: '未配置', tone: 'warn' },
  exceeded: { label: '超限降级', tone: 'bad' },
}

function runMeta(status: string) {
  return RUN_META[status] ?? { label: status || '未知状态', tone: 'neutral' as Tone }
}

function budgetMeta(status: string) {
  return BUDGET_META[status] ?? { label: status || '未知', tone: 'neutral' as Tone }
}

function WatchSummary({ watch }: { watch: OpportunityWatchStatus }) {
  const sources = Object.entries(watch.sources ?? {})
  const file = watch.analyst_file
  const analystText = file.loaded
    ? `分析员关注清单：${file.count} 条${file.skipped ? `（跳过 ${file.skipped} 条）` : ''}`
    : `分析员关注清单：${file.error || '未加载'}`
  return (
    <div className="opp-mail-row">
      <div className="opp-mail-row-main">
        <span className="opp-mail-label">关注股票池（只读，自选 / 最新持仓 / 分析员清单）</span>
        <span className="opp-mail-value">
          {watch.total} 只（自选 {watch.from_watchlist} · 持仓 {watch.from_positions} · 分析员{' '}
          {watch.from_analyst}）
        </span>
        <div className="opp-mail-layers">
          {sources.map(([label, count]) => (
            <span className="opp-mail-layer" key={label}>
              {label} {count}
            </span>
          ))}
        </div>
        <span className="opp-mail-sub opp-mail-sub--left">
          {analystText}
          {' · '}
          {file.path || '未配置路径'}
        </span>
        <span className="opp-mail-sub opp-mail-sub--left">
          {`首次基线：${watch.baseline_at ? dateTime(watch.baseline_at) : '待建立'}`}
          {' · '}
          {`上次关注更新：${watch.last_notified_at ? dateTime(watch.last_notified_at) : '暂无'}`}
          {' · '}
          {`同事件冷却 ${watch.cooldown_days} 天 · 规则去重 ${watch.rule_dedup_days} 天`}
        </span>
      </div>
      <div className="opp-mail-row-side">
        <StateTag tone={watch.total > 0 ? 'ok' : 'neutral'}>
          {watch.total > 0 ? `${watch.total} 只` : '空'}
        </StateTag>
      </div>
    </div>
  )
}

function RunLine({ run }: { run: OpportunityMailRun }) {
  const meta = runMeta(run.status)
  const detail = (run.detail ?? {}) as {
    pipeline?: {
      failures?: Array<{ stage?: string; market?: string; code?: string; reason?: string }>
      warnings?: string[]
    }
  }
  const failures = detail.pipeline?.failures ?? []
  const warnings = detail.pipeline?.warnings ?? []
  const firstFailure = failures[0]
  return (
    <div className="opp-mail-run">
      <div className="opp-mail-run-head">
        <StateTag tone={meta.tone}>{meta.label}</StateTag>
        <span className="opp-mail-run-time">{dateTime(run.ran_at)}</span>
      </div>
      {run.reason ? <div className="opp-mail-run-reason">{run.reason}</div> : null}
      {firstFailure ? (
        <div className="opp-mail-run-reason">
          {`失败 ${failures.length} 条：${[firstFailure.stage, firstFailure.market, firstFailure.code].filter(Boolean).join(' ')} ${firstFailure.reason || ''}`.trim()}
        </div>
      ) : null}
      {warnings.length > 0 ? (
        <div className="opp-mail-run-reason">{`提示：${warnings[0]}`}</div>
      ) : null}
    </div>
  )
}

/**
 * 设置 → 机会邮件（只主人可见，接口也会再校验主人角色）。
 * 开关持久化在 user_settings，默认关闭；每日预算来自环境变量，单位 Agent 燃料值/天（不是 token），
 * 默认 14285 = 200 档 Medium 100,000/月 ÷7 向下取整；0 = 未配置/关闭。
 */
export default function OpportunityMailPanel() {
  const [data, setData] = useState<OpportunityMailStatus | null>(null)
  const [loading, setLoading] = useState(true)
  const [failed, setFailed] = useState(false)
  const [toggling, setToggling] = useState(false)
  const [testing, setTesting] = useState(false)

  const load = useCallback(async () => {
    setFailed(false)
    try {
      setData(await api.opportunityMail())
    } catch (error) {
      setFailed(true)
      message.error(error instanceof Error ? error.message : '加载机会邮件状态失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  const toggle = async (checked: boolean) => {
    if (!data || toggling) return
    setToggling(true)
    try {
      const next = await api.updateOpportunityMail({ enabled: checked })
      setData(next)
      message.success(checked ? '机会邮件已开启' : '机会邮件已关闭')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '保存开关失败')
      await load()
    } finally {
      setToggling(false)
    }
  }

  const sendTest = async () => {
    if (testing) return
    setTesting(true)
    try {
      const result = await api.sendOpportunityMailTest()
      message.success(result.detail || '测试邮件已发送')
      await load()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '测试邮件发送失败')
      await load()
    } finally {
      setTesting(false)
    }
  }

  if (loading && !data) {
    return (
      <div className="opp-mail-loading">
        <Spin size="small" /> 正在加载机会邮件状态…
      </div>
    )
  }
  if (failed && !data) {
    return <p className="opp-mail-empty">机会邮件状态加载失败，请稍后重试。</p>
  }
  if (!data) return null

  const channel = data.mail_channel
  const budget = data.budget
  const bmeta = budgetMeta(budget.status)
  const runs = data.runs ?? []
  const pipeline = data.pipeline
  const cache = pipeline?.cache
  const layers = pipeline?.usage_today ?? []
  const schedule = data.schedule

  return (
    <div className="opp-mail-panel">
      <div className="opp-mail-switch-row">
        <div className="opp-mail-switch-copy">
          <span className="opp-mail-switch-title">机会邮件（每天 08:00、17:00）</span>
          <span className="status-sub">
            {data.enabled
              ? `已开启：${schedule?.label || '每天 08:00、17:00（Asia/Shanghai）'} 检查；新机会优先、剩余位置给关注股票更新，按 L2 粗看 → L3 独立核查 → 估值员 → L4 成稿，预算内且通过核查才发信`
              : '未开启（默认最安全档）：每天 08:00 / 17:00 检查直接跳过，不发任何邮件'}
          </span>
        </div>
        <span className="opp-mail-switch-wrap">
          <Switch
            checked={data.enabled}
            loading={toggling}
            disabled={toggling}
            onChange={(checked) => void toggle(checked)}
            aria-label="机会邮件开关"
          />
        </span>
      </div>

      {schedule ? (
        <div className="opp-mail-row">
          <div className="opp-mail-row-main">
            <span className="opp-mail-label">调度</span>
            <span className="opp-mail-value">{schedule.label}</span>
            <span className="opp-mail-sub opp-mail-sub--left">
              下一轮：{schedule.next_run_label}（每天两次）
            </span>
          </div>
          <div className="opp-mail-row-side">
            <StateTag tone={data.enabled ? 'ok' : 'neutral'}>
              {data.enabled ? '每日两次' : '未开启'}
            </StateTag>
          </div>
        </div>
      ) : null}

      <div className="opp-mail-row">
        <div className="opp-mail-row-main">
          <span className="opp-mail-label">发信通道</span>
          <span className="opp-mail-value">alert-mail QQ SMTP</span>
        </div>
        <div className="opp-mail-row-side">
          <StateTag tone={channel.configured ? 'ok' : 'bad'}>
            {channel.configured ? '已配置' : '未配置'}
          </StateTag>
          {channel.configured ? (
            <span className="opp-mail-sub">
              {channel.host}:{channel.port} · 收件 {channel.to_masked || '—'}
            </span>
          ) : (
            <span className="opp-mail-sub">{channel.error || '未找到 alert-mail 配置'}</span>
          )}
        </div>
      </div>

      {data.watch ? <WatchSummary watch={data.watch} /> : null}

      {pipeline ? (
        <>
          <div className="opp-mail-row">
            <div className="opp-mail-row-main">
              <span className="opp-mail-label">模型流水线</span>
              <span className="opp-mail-value">L2 粗看 → L3 独立核查 → 估值员 → L4 成稿</span>
              <span className="opp-mail-sub opp-mail-sub--left">
                {pipeline.stages
                  .map((stage) => `${stage.label}：${stage.model}`)
                  .join(' · ')}
              </span>
            </div>
            <div className="opp-mail-row-side">
              <StateTag tone={pipeline.ready ? 'ok' : 'warn'}>
                {pipeline.ready ? '已接入' : '未接入'}
              </StateTag>
              <span className="opp-mail-sub">版本 {pipeline.version}</span>
            </div>
          </div>

          <div className="opp-mail-row">
            <div className="opp-mail-row-main">
              <span className="opp-mail-label">缓存（输入不变复用，不重复调模型）</span>
              <span className="opp-mail-value">
                {cache
                  ? cache.enabled
                    ? `${cache.entries} 条 · 命中 ${cache.hits} 次`
                    : '已关闭'
                  : '—'}
              </span>
              <span className="opp-mail-sub opp-mail-sub--left">
                {cache
                  ? `TTL ${cache.ttl_hours}h · 失败缓存 ${cache.failure_ttl_minutes}min · 与 30 天发送去重独立`
                  : ''}
              </span>
            </div>
            <div className="opp-mail-row-side">
              <StateTag tone={cache?.enabled ? 'ok' : 'neutral'}>
                {cache?.enabled ? '已开启' : '已关闭'}
              </StateTag>
              <span className="opp-mail-sub">
                {cache ? `有效 ${cache.active} · 过期 ${cache.expired}` : ''}
              </span>
            </div>
          </div>

          <div className="opp-mail-row opp-mail-row--column">
            <div className="opp-mail-row-main">
              <span className="opp-mail-label">
                今日各层用量（token / {budget.unit}）
              </span>
              <div className="opp-mail-layers">
                {layers.map((layer) => (
                  <span className="opp-mail-layer" key={layer.layer}>
                    {layer.layer_label} {layer.calls} 次 · {layer.total_tokens} token ·{' '}
                    {layer.fuel_units} 燃料值
                  </span>
                ))}
              </div>
            </div>
          </div>
        </>
      ) : null}

      <div className="opp-mail-row">
        <div className="opp-mail-row-main">
          <span className="opp-mail-label">每日预算（{budget.unit}）</span>
          <span className="opp-mail-value">
            {budget.configured
              ? `${budget.used_fuel} / ${budget.daily_fuel_budget} ${budget.unit}/天（${budget.day}）`
              : '未配置（默认只出规则筛结果）'}
          </span>
        </div>
        <div className="opp-mail-row-side">
          <StateTag tone={bmeta.tone}>{bmeta.label}</StateTag>
          <span className="opp-mail-sub">{budget.message}</span>
        </div>
      </div>

      <div className="opp-mail-row opp-mail-row--column">
        <div className="opp-mail-row-main">
          <span className="opp-mail-label">上次检查</span>
          {data.last_run ? (
            <span className="opp-mail-value">{dateTime(data.last_run.ran_at)}</span>
          ) : (
            <span className="opp-mail-value">还没有检查记录</span>
          )}
        </div>
        {runs.length > 0 ? (
          <div className="opp-mail-runs">
            {runs.slice(0, 4).map((run) => (
              <RunLine key={run.id} run={run} />
            ))}
          </div>
        ) : null}
      </div>

      <div className="opp-mail-foot">
        <div className="opp-mail-notes">
          <p className="opp-mail-note">{data.pipeline_note}</p>
          {pipeline?.fuel_conversion ? (
            <p className="opp-mail-note">
              {`燃料值换算：${pipeline.fuel_conversion.note}`}
            </p>
          ) : null}
        </div>
        <div className="opp-mail-actions">
          <Popconfirm
            title="发送一封明确标注【测试】的验证邮件？"
            description="会发到 alert-mail 配置的告警收件箱，不占机会去重与预算。"
            okText="发送测试"
            cancelText="先不发"
            onConfirm={() => void sendTest()}
            disabled={!channel.configured || testing}
          >
            <Button loading={testing} disabled={!channel.configured}>
              发送测试邮件
            </Button>
          </Popconfirm>
        </div>
      </div>
    </div>
  )
}
