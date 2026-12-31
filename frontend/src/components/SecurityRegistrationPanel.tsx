import { useCallback, useEffect, useState } from 'react'
import { Button, Empty, Spin, message } from 'antd'
import { api } from '../api'
import { dateTime } from '../format'
import { StateTag, type Tone } from './StateTag'
import type {
  SecurityRegistrationRecord,
  SecurityRegistrationStatus,
} from '../types'

const STATUS_META: Record<SecurityRegistrationStatus, { label: string; tone: Tone }> = {
  pending: { label: '待批准', tone: 'warn' },
  approved: { label: '已批准', tone: 'ok' },
  rejected: { label: '已忽略', tone: 'neutral' },
  expired: { label: '已过期', tone: 'bad' },
  revoked: { label: '已撤销', tone: 'bad' },
}

/**
 * 设置 → 标的补登记记录（只主人可见，接口也会再校验主人角色）。
 * 待批准记录存在库里，刷新页面后还能批准、忽略；已批准的手工补登记可撤销。
 */
export default function SecurityRegistrationPanel() {
  const [items, setItems] = useState<SecurityRegistrationRecord[]>([])
  const [loading, setLoading] = useState(true)
  const [failed, setFailed] = useState(false)
  const [busyId, setBusyId] = useState<number | null>(null)

  const load = useCallback(async () => {
    setLoading(true)
    setFailed(false)
    try {
      const data = await api.securityRegistrationRequests()
      setItems(data.items ?? [])
    } catch (error) {
      setFailed(true)
      message.error(error instanceof Error ? error.message : '加载补登记记录失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  const replace = (record: SecurityRegistrationRecord) => {
    setItems((prev) => prev.map((item) => (item.id === record.id ? record : item)))
  }

  const act = async (
    record: SecurityRegistrationRecord,
    kind: 'approve' | 'reject' | 'revoke',
  ) => {
    setBusyId(record.id)
    try {
      if (kind === 'approve') {
        const result = await api.securityRegistrationApprove(record.id)
        replace(result.record)
        message.success(
          `已补登记为公募 REIT${result.security ? ` #${result.security.id}` : ''}`,
        )
      } else if (kind === 'reject') {
        const result = await api.securityRegistrationReject(record.id)
        replace(result.record)
        message.info('已记录为暂不登记')
      } else {
        const result = await api.securityRegistrationRevoke(record.id)
        replace(result.record)
        message.success(
          result.result.security_kept
            ? '已撤销：标的池已停用，已有引用数据保留'
            : '已撤销：标的池已停用并清理了未引用的标的行',
        )
      }
    } catch (error) {
      message.error(error instanceof Error ? error.message : '操作失败')
      void load()
    } finally {
      setBusyId(null)
    }
  }

  if (loading && items.length === 0) {
    return (
      <div className="registration-panel registration-panel--loading">
        <Spin size="small" /> 正在加载补登记记录…
      </div>
    )
  }
  if (failed && items.length === 0) {
    return (
      <div className="registration-panel">
        <p className="registration-empty">补登记记录加载失败，请稍后重试。</p>
      </div>
    )
  }
  if (items.length === 0) {
    return (
      <div className="registration-panel">
        <Empty
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description="还没有补登记记录"
        />
        <p className="registration-empty">
          在助理里说「把某只标的补登记成 REIT」会生成确认卡，点「确认补登记」后这里会留下记录。
        </p>
      </div>
    )
  }

  return (
    <div className="registration-panel">
      <div className="registration-list">
        {items.map((record) => {
          const meta = STATUS_META[record.status] ?? { label: record.status, tone: 'neutral' as Tone }
          const busy = busyId === record.id
          return (
            <div className="registration-item" key={record.id}>
              <div className="registration-head">
                <span className="registration-name">
                  {record.name}
                  <span className="registration-symbol">{record.symbol}</span>
                </span>
                <StateTag tone={meta.tone}>{meta.label}</StateTag>
              </div>
              <div className="registration-meta">
                <span>代码 {record.code}</span>
                <span>市场 {record.market || 'A'}</span>
                <span>推测板块 {record.proposed_industry || 'REIT'}</span>
              </div>
              {record.reason ? (
                <div className="registration-line">原因：{record.reason}</div>
              ) : null}
              <div className="registration-line registration-events">
                <span>提出人：{record.requester || '—'}</span>
                <span>提出时间：{dateTime(record.created_at)}</span>
                {record.status === 'pending' ? (
                  <span>过期时间：{dateTime(record.expires_at)}</span>
                ) : null}
                {record.decided_by ? (
                  <span>
                    {record.status === 'rejected' ? '忽略人' : '批准人'}：
                    {record.decided_by}
                  </span>
                ) : null}
                {record.decided_at ? (
                  <span>
                    {record.status === 'rejected' ? '忽略时间' : '批准时间'}：
                    {dateTime(record.decided_at)}
                  </span>
                ) : null}
                {record.revoked_by ? <span>撤销人：{record.revoked_by}</span> : null}
                {record.revoked_at ? (
                  <span>撤销时间：{dateTime(record.revoked_at)}</span>
                ) : null}
                {record.security_id ? <span>标的 ID：{record.security_id}</span> : null}
              </div>
              <div className="registration-actions">
                {record.status === 'pending' ? (
                  <>
                    <Button
                      size="small"
                      type="primary"
                      loading={busy}
                      onClick={() => void act(record, 'approve')}
                    >
                      批准
                    </Button>
                    <Button
                      size="small"
                      disabled={busy}
                      onClick={() => void act(record, 'reject')}
                    >
                      忽略
                    </Button>
                  </>
                ) : null}
                {record.status === 'approved' && record.can_revoke ? (
                  <Button
                    size="small"
                    danger
                    loading={busy}
                    onClick={() => void act(record, 'revoke')}
                  >
                    撤销
                  </Button>
                ) : null}
                {record.status === 'approved' && !record.can_revoke ? (
                  <span className="registration-hint">
                    官方同步名单里的标的，不能撤销补登记
                  </span>
                ) : null}
              </div>
            </div>
          )
        })}
      </div>
    </div>
  )
}
