import { useEffect, useState } from 'react'
import { DatePicker, Form, Input, InputNumber, Modal, Segmented, Select, message } from 'antd'
import dayjs, { type Dayjs } from 'dayjs'
import { api } from '../api'
import { REASON_TAGS } from '../trainingShared'
import type { SecuritySearchItem, TradeItem } from '../types'

/** 记录交易的动作。只记事实，不含任何建议。 */
const ACTIONS = [
  { label: '买入', value: 'buy' },
  { label: '加仓', value: 'add' },
  { label: '卖出', value: 'sell' },
  { label: '减仓', value: 'reduce' },
  { label: '持有', value: 'hold' },
]

type Action = 'buy' | 'add' | 'sell' | 'reduce' | 'hold'

/** 老记录里可能有 note 之类的动作：不在五档里就退回「买入」。 */
function toAction(value: string): Action {
  return ACTIONS.some((action) => action.value === value) ? (value as Action) : 'buy'
}

interface FormValues {
  side: 'buy' | 'add' | 'sell' | 'reduce' | 'hold'
  trade_date: Dayjs
  price?: number | null
  shares?: number | null
  fee?: number | null
  reason?: string
  /** 训练场模拟专用：理由标签（必选）/ 计划持有 / 失效条件。 */
  reason_tag?: string
  horizon?: string
  invalidation?: string
  /** 手动填代码时用：标的池里找不到的票也能记。 */
  stock_market?: 'A' | 'HK'
  stock_code?: string
  stock_name?: string
}

type Picked = { market: string; code: string; name: string }

function yuan(value: number) {
  return '¥' + value.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

/**
 * 记录交易：我在券商那边下了单 / 成交了，回这里手动同步记一笔。
 * 只记事实，系统不给建议；记完的交易进「我的 → 交易」，快照日之后的还会叠到持仓上。
 * 传 trade 就是改一笔已有的手动记录：股票固定不变，只改动作 / 日期 / 价量费 / 理由。
 */
export default function RecordTradeModal({
  open,
  market,
  code,
  name,
  trade,
  account = 'real',
  initialSide = 'buy',
  onClose,
  onSaved,
}: {
  open: boolean
  /** 从个股页 / 持仓行记录交易时固定股票；不传就在弹窗里搜一只。 */
  market?: string
  code?: string
  name?: string
  /** 有值时是修改手动记录，不显示搜股；市场 / 代码 / 名称不让改。 */
  trade?: TradeItem | null
  /** 训练场模拟账户：显示理由标签 / 计划持有 / 失效条件，不填手续费（自动算）。 */
  account?: 'real' | 'sim'
  /** 模拟「只记持有」进来时默认动作。 */
  initialSide?: Action
  onClose: () => void
  onSaved: () => void
}) {
  const [form] = Form.useForm<FormValues>()
  const sim = account === 'sim'
  const editing = Boolean(trade)
  const fixed = Boolean(code) || editing
  const fixedMarket = editing ? (trade?.market ?? 'A') : (market ?? 'A')
  const fixedCode = editing ? (trade?.code ?? '') : (code ?? '')
  const fixedName = editing ? (trade?.name ?? '') : (name ?? '')
  const [picked, setPicked] = useState<Picked | null>(null)
  const [manual, setManual] = useState(false)
  const [keyword, setKeyword] = useState('')
  const [hits, setHits] = useState<SecuritySearchItem[]>([])
  const [searching, setSearching] = useState(false)
  const [side, setSide] = useState<FormValues['side']>('buy')
  const [amount, setAmount] = useState<number | null>(null)
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    if (!open) return
    setPicked(code ? { market: market ?? 'A', code, name: name ?? '' } : null)
    setManual(false)
    setKeyword('')
    setHits([])
    setSide(trade ? toAction(trade.side) : initialSide)
    setAmount(trade && trade.price != null && trade.shares != null ? trade.price * trade.shares : null)
    // 只在打开那一刻重置，避免外面重渲染冲掉正在填的数（依赖故意只写 [open]）
  }, [open])

  const search = async (value: string) => {
    const q = value.trim()
    if (!q) {
      setHits([])
      return
    }
    setSearching(true)
    try {
      const body = await api.securitiesSearch(q, 8)
      setHits(body.items)
      if (!body.items.length) {
        message.info(body.ready ? '没找到这只票，可以手动填代码' : '标的池还没同步好，可以手动填代码')
      }
    } catch (error) {
      message.error(error instanceof Error ? error.message : '搜索失败')
    } finally {
      setSearching(false)
    }
  }

  const pick = (item: SecuritySearchItem) => {
    setPicked({ market: item.market, code: item.code, name: item.name })
    setHits([])
    setKeyword('')
    setSide('buy')
    setAmount(null)
  }

  const startManual = () => {
    setManual(true)
    setSide('buy')
    setAmount(null)
  }

  const onValuesChange = (_changed: Partial<FormValues>, all: FormValues) => {
    if (all.side) setSide(all.side)
    const price = typeof all.price === 'number' ? all.price : null
    const shares = typeof all.shares === 'number' ? all.shares : null
    setAmount(price != null && shares != null ? price * shares : null)
  }

  const submit = async () => {
    if (!fixed && !picked && !manual) {
      message.warning('先选一只股票')
      return
    }
    const values = await form.validateFields().catch(() => null)
    if (!values) return
    const tradeDate = values.trade_date.format('YYYY-MM-DD')
    if (editing && trade) {
      setSaving(true)
      try {
        await api.updateTrade(trade.id, {
          side: values.side,
          trade_date: tradeDate,
          price: values.price ?? null,
          shares: values.shares ?? null,
          reason: values.reason ?? '',
          ...(sim
            ? {
                reason_tag: values.reason_tag ?? '',
                horizon: values.horizon ?? '',
                invalidation: values.invalidation ?? '',
              }
            : { fee: values.fee ?? null }),
        })
        message.success('已保存')
        onSaved()
        onClose()
      } catch (error) {
        message.error(error instanceof Error ? error.message : '保存失败')
      } finally {
        setSaving(false)
      }
      return
    }
    const pickedMarket = fixed
      ? fixedMarket
      : manual
        ? (values.stock_market ?? 'A')
        : (picked?.market ?? 'A')
    const pickedCode = fixed ? fixedCode : manual ? (values.stock_code ?? '').trim() : (picked?.code ?? '')
    const pickedName = fixed ? fixedName : manual ? (values.stock_name ?? '').trim() : (picked?.name ?? '')
    if (!pickedCode) {
      message.warning('填代码')
      return
    }
    setSaving(true)
    try {
      await api.recordTrade({
        market: pickedMarket,
        code: pickedCode,
        side: values.side,
        trade_date: tradeDate,
        price: values.price ?? null,
        shares: values.shares ?? null,
        reason: values.reason ?? '',
        name: pickedName,
        ...(sim
          ? {
              account: 'sim' as const,
              reason_tag: values.reason_tag ?? '',
              horizon: values.horizon ?? '',
              invalidation: values.invalidation ?? '',
            }
          : { fee: values.fee ?? null }),
      })
      message.success(sim ? '已记下' : '已记录交易')
      onSaved()
      onClose()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '记录失败')
    } finally {
      setSaving(false)
    }
  }

  const titleName = fixed ? (fixedName || fixedCode) : picked ? (picked.name || picked.code) : ''
  const initialMarket = fixed ? (fixedMarket === 'HK' ? 'HK' : 'A') : picked?.market === 'HK' ? 'HK' : 'A'
  const initialValues = trade
    ? {
        side: toAction(trade.side),
        trade_date: trade.trade_date ? dayjs(trade.trade_date) : dayjs(),
        price: trade.price ?? undefined,
        shares: trade.shares ?? undefined,
        fee: trade.fee ?? undefined,
        reason: trade.reason || '',
        reason_tag: trade.reason_tag || undefined,
        horizon: trade.horizon || '',
        invalidation: trade.invalidation || '',
      }
    : {
        side: initialSide,
        trade_date: dayjs(),
        stock_market: manual ? 'A' : initialMarket,
        horizon: '',
        invalidation: '',
      }

  return (
    <Modal
      open={open}
      title={
        editing
          ? titleName
            ? `${sim ? '修改模拟记录' : '修改交易'} · ${titleName}`
            : sim
              ? '修改模拟记录'
              : '修改交易'
          : titleName
            ? `${sim ? '只记持有' : '记录交易'} · ${titleName}`
            : sim
              ? '只记持有'
              : '记录交易'
      }
      width={560}
      onCancel={onClose}
      onOk={() => void submit()}
      okText={editing ? '保存' : sim ? '记下' : '记录'}
      cancelText="取消"
      confirmLoading={saving}
      destroyOnHidden
    >
      {!fixed && !picked && !manual ? (
        <div className="pick-box trade-pick">
          <Input.Search
            value={keyword}
            onChange={(event) => setKeyword(event.target.value)}
            onSearch={(value) => void search(value)}
            placeholder="代码、名称或拼音，例如 600519 / 茅台"
            loading={searching}
            allowClear
          />
          {hits.length ? (
            <div className="pick-list">
              {hits.map((item) => (
                <button
                  type="button"
                  key={`${item.market}:${item.code}`}
                  className="pick-row"
                  onClick={() => pick(item)}
                >
                  <strong>{item.name}</strong>
                  <span>
                    {item.code}
                    {item.market === 'HK' ? ' · 港股' : ''}
                    {item.industry ? ' · ' + item.industry : ''}
                  </span>
                </button>
              ))}
            </div>
          ) : null}
          <button type="button" className="trade-pick-link" onClick={startManual}>找不到？手动填代码</button>
        </div>
      ) : null}
      {fixed || picked || manual ? (
        <Form
          key={trade ? `trade-${trade.id}` : 'new'}
          form={form}
          layout="vertical"
          size="small"
          initialValues={initialValues}
          onValuesChange={onValuesChange}
        >
          {manual && !fixed && !picked ? (
            <>
              <Form.Item name="stock_market" label="市场">
                <Segmented options={[{ label: 'A 股', value: 'A' }, { label: '港股', value: 'HK' }]} block />
              </Form.Item>
              <Form.Item name="stock_code" label="代码" rules={[{ required: true, message: '填代码' }]}>
                <Input maxLength={12} placeholder="例如 600519 / 00700" />
              </Form.Item>
              <Form.Item name="stock_name" label="名称">
                <Input maxLength={40} placeholder="可不填" />
              </Form.Item>
            </>
          ) : null}
          <Form.Item name="side" label="动作">
            <Segmented options={ACTIONS} block />
          </Form.Item>
          <Form.Item name="trade_date" label="日期" rules={[{ required: true, message: '日期要填' }]}>
            <DatePicker
              style={{ width: '100%' }}
              allowClear={false}
              disabledDate={
                sim
                  ? (current) => Boolean(current) && current.startOf('day').isAfter(dayjs().startOf('day'))
                  : undefined
              }
            />
          </Form.Item>
          <div className={`trade-form-grid${sim ? ' sim-two' : ''}`}>
            <Form.Item name="price" label="价格" rules={side === 'hold' ? [] : [{ required: true, message: '填价格' }]}>
              <InputNumber style={{ width: '100%' }} min={0} precision={3} placeholder="成交价" />
            </Form.Item>
            <Form.Item name="shares" label="股数" rules={side === 'hold' ? [] : [{ required: true, message: '填股数' }]}>
              <InputNumber
                style={{ width: '100%' }}
                min={0}
                step={sim && fixedMarket === 'HK' ? 1 : 100}
                placeholder="股数"
              />
            </Form.Item>
            {!sim ? (
              <Form.Item name="fee" label="手续费">
                <InputNumber style={{ width: '100%' }} min={0} precision={2} placeholder="选填" />
              </Form.Item>
            ) : null}
          </div>
          <div className="trade-amount">
            <span>{sim ? '成交金额（手续费自动算）' : '成交金额'}</span>
            <strong>{amount == null ? '—' : yuan(amount)}</strong>
          </div>
          {sim ? (
            <Form.Item
              name="reason_tag"
              label="理由标签"
              rules={[{ required: true, message: '选一个理由标签' }]}
            >
              <Select
                placeholder="选一个理由标签（必选）"
                options={REASON_TAGS.map((tag) => ({ label: tag, value: tag }))}
              />
            </Form.Item>
          ) : null}
          <Form.Item name="reason" label="理由" style={{ marginBottom: sim ? undefined : 0 }}>
            <Input maxLength={120} placeholder="一句话事实，例如「PE 三年分位 12%」" />
          </Form.Item>
          {sim ? (
            <div className="trade-form-grid sim-two" style={{ marginBottom: 0 }}>
              <Form.Item name="horizon" label="计划持有（选填）" style={{ marginBottom: 0 }}>
                <Input maxLength={60} placeholder="例如 3 个月" />
              </Form.Item>
              <Form.Item name="invalidation" label="失效条件（选填）" style={{ marginBottom: 0 }}>
                <Input maxLength={120} placeholder="例如 跌破成本 20%" />
              </Form.Item>
            </div>
          ) : null}
        </Form>
      ) : null}
    </Modal>
  )
}
