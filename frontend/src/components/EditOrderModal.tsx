import { useEffect, useState } from 'react'
import { App, InputNumber, Modal } from 'antd'
import { api } from '../api'
import type { SimOrder } from '../types'
import { lotSize } from '../trainingShared'

/** 改单弹窗：只改挂单中的委托价 / 数量；保存后后端会重算冻结并尝试按现价成交。 */
export default function EditOrderModal({
  order,
  onClose,
  onSaved,
}: {
  order: SimOrder | null
  onClose: () => void
  onSaved: () => void
}) {
  const { message } = App.useApp()
  const [price, setPrice] = useState<number | null>(null)
  const [shares, setShares] = useState<number | null>(null)
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    if (!order) return
    setPrice(order.price)
    setShares(order.shares)
  }, [order])

  const market = order?.market ?? 'A'
  const lot = lotSize(market)
  const sideText = order?.side === 'sell' ? '卖出' : '买入'

  const submit = async () => {
    if (!order) return
    if (!(price != null && price > 0)) {
      message.warning('填一个大于 0 的价格')
      return
    }
    if (!(shares != null && shares > 0)) {
      message.warning('填一个大于 0 的股数')
      return
    }
    if (market === 'A' && Math.abs(shares % 100) > 1e-6) {
      message.warning('A 股数量要 100 股的整数倍')
      return
    }
    if (Math.abs(shares - Math.round(shares)) > 1e-6) {
      message.warning('股数要整数')
      return
    }
    setSaving(true)
    try {
      const body = await api.trainingOrderUpdate(order.id, { price, shares })
      if (body.status === 'filled') {
        const filled = body.filled_price ?? body.price
        message.success(`已改单并成交 · 成交价 ${filled.toFixed(2)}`)
      } else {
        message.success('已改单')
      }
      onSaved()
      onClose()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '改单失败')
    } finally {
      setSaving(false)
    }
  }

  return (
    <Modal
      open={Boolean(order)}
      title={order ? `改单 · ${order.name || order.code}` : '改单'}
      okText="保存"
      cancelText="取消"
      confirmLoading={saving}
      onOk={() => void submit()}
      onCancel={onClose}
      width={420}
    >
      {order ? (
        <div className="order-edit">
          <div className="order-edit-meta">
            {order.code}
            {order.market === 'HK' ? ' · 港股' : ' · A股'} · {sideText} · 挂单中
          </div>
          <div className="trade-form-grid sim-two">
            <div className="sim-field">
              <div className="sim-field-label">
                <span>委托价</span>
                <span>限价</span>
              </div>
              <InputNumber
                size="small"
                value={price}
                onChange={(value) => setPrice(typeof value === 'number' ? value : null)}
                min={0}
                step={0.01}
                precision={2}
                style={{ width: '100%' }}
              />
            </div>
            <div className="sim-field">
              <div className="sim-field-label">
                <span>数量</span>
                <span>{lot === 100 ? '100 股整数倍' : '1 股起'}</span>
              </div>
              <InputNumber
                size="small"
                value={shares}
                onChange={(value) => setShares(typeof value === 'number' ? value : null)}
                min={0}
                step={lot}
                precision={0}
                style={{ width: '100%' }}
              />
            </div>
          </div>
          <div className="order-edit-note">
            改完重新校验冻结资金 / 可卖；现价已满足条件时，保存后直接按现价成交。
          </div>
        </div>
      ) : null}
    </Modal>
  )
}
