import { useCallback, useEffect, useRef, useState } from 'react'
import { App, Button, Card, Checkbox, Input, InputNumber, Segmented } from 'antd'
import { api } from '../api'
import { signedPct } from '../format'
import type { SecuritySearchItem, SimAccount, TrainingQuote } from '../types'
import {
  REASON_TAGS,
  calcFee,
  lotSize,
  maxBuyShares,
  pnlClass,
  quickBuyShares,
  quickSellShares,
  ratePct,
  round2,
  signedMoney,
  yuan,
} from '../trainingShared'

const CONFIRM_KEY = 'alphadesk.sim.confirmOrder'

function readConfirmOn(): boolean {
  try {
    const raw = window.localStorage.getItem(CONFIRM_KEY)
    return raw == null ? true : raw === '1'
  } catch {
    return true
  }
}

export interface OrderRequest {
  /** 每次点行内按钮都换一个 key，触发面板带入这只票。 */
  key: number
  market: string
  code: string
  name: string
  side: 'buy' | 'sell'
}

interface PickedSecurity {
  market: string
  code: string
  name: string
  price: number | null
  prevClose: number | null
  changePct: number | null
  /** 涨跌停参考价（仅 A 股有；只提示不拦单）。 */
  limitUp: number | null
  limitDown: number | null
}

/**
 * 模拟下单面板：像券商 App 的买入 / 卖出那一块。
 * 价格默认跟现价，手动改过后行情刷新不再覆盖；下限价委托——
 * 买现价 ≤ 限价、卖现价 ≥ 限价立即按现价成交，否则挂单等成交（当日有效）。
 */
export default function TradeOrderPanel({
  account,
  request,
  quote,
  onDone,
  onPick,
}: {
  account: SimAccount
  request: OrderRequest | null
  /** 当前标的行情：来自交易页的统一轮询（10 秒 / 休市停），面板不再自己拉 */
  quote: TrainingQuote | null
  onDone: () => void
  /** 面板里换了一只票（搜索 / 手填代码）时通知交易页，让 K 线和自选高亮跟着走。 */
  onPick?: (security: { market: string; code: string; name: string }) => void
}) {
  const { modal, message } = App.useApp()
  const onPickRef = useRef(onPick)
  useEffect(() => {
    onPickRef.current = onPick
  }, [onPick])
  const [side, setSide] = useState<'buy' | 'sell'>('buy')
  const [picked, setPicked] = useState<PickedSecurity | null>(null)
  const [keyword, setKeyword] = useState('')
  const [hits, setHits] = useState<SecuritySearchItem[]>([])
  const [searching, setSearching] = useState(false)
  const [price, setPrice] = useState<number | null>(null)
  const [shares, setShares] = useState<number | null>(null)
  const [reasonTag, setReasonTag] = useState('')
  const [horizon, setHorizon] = useState('')
  const [invalidation, setInvalidation] = useState('')
  const [moreOpen, setMoreOpen] = useState(false)
  const [confirmOn, setConfirmOn] = useState<boolean>(readConfirmOn)
  const [submitting, setSubmitting] = useState(false)
  const [priceTouched, setPriceTouched] = useState(false)
  const priceTouchedRef = useRef(false)

  const markPriceTouched = useCallback((touched: boolean) => {
    priceTouchedRef.current = touched
    setPriceTouched(touched)
  }, [])

  const takeSecurity = useCallback(
    (market: string, code: string, name: string) => {
      const next: PickedSecurity = {
        market,
        code,
        name,
        price: null,
        prevClose: null,
        changePct: null,
        limitUp: null,
        limitDown: null,
      }
      setPicked(next)
      setHits([])
      setKeyword('')
      markPriceTouched(false)
      setPrice(null)
      setShares(null)
    },
    [markPriceTouched],
  )

  useEffect(() => {
    if (!request) return
    setSide(request.side)
    takeSecurity(request.market, request.code, request.name)
  }, [request, takeSecurity])

  const pickedMarket = picked?.market ?? ''
  const pickedCode = picked?.code ?? ''
  // 面板只跟交易页统一轮询的行情（10 秒 / 后台与休市停），不再另开一条取价
  useEffect(() => {
    if (!quote || !pickedMarket || !pickedCode) return
    if (quote.market !== pickedMarket || quote.code !== pickedCode) return
    setPicked((prev) => {
      if (!prev || prev.market !== pickedMarket || prev.code !== pickedCode) return prev
      return {
        ...prev,
        name: prev.name || quote.name,
        price: quote.price,
        prevClose: quote.prev_close,
        changePct: quote.change_pct,
        limitUp: quote.limit_up,
        limitDown: quote.limit_down,
      }
    })
    if (quote.price != null && !priceTouchedRef.current) setPrice(quote.price)
  }, [quote, pickedMarket, pickedCode])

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
        message.info(body.ready ? '没找到这只票，可以直接填代码' : '标的池还没同步好，可以直接填代码')
      }
    } catch (error) {
      message.error(error instanceof Error ? error.message : '搜索失败')
    } finally {
      setSearching(false)
    }
  }

  const pick = (item: SecuritySearchItem) => {
    takeSecurity(item.market, item.code, item.name)
    onPickRef.current?.({ market: item.market, code: item.code, name: item.name })
  }

  const rawKeyword = keyword.trim()
  const manualCode = /^\d{4,6}$/.test(rawKeyword) ? rawKeyword : ''

  const pickManual = () => {
    if (!manualCode) return
    const isA = manualCode.length >= 6
    const market = isA ? 'A' : 'HK'
    const code = isA ? manualCode : manualCode.padStart(5, '0')
    takeSecurity(market, code, '')
    onPickRef.current?.({ market, code, name: '' })
  }

  const resetPick = () => {
    setPicked(null)
    setHits([])
    markPriceTouched(false)
    setPrice(null)
    setShares(null)
  }

  const position = picked
    ? account.positions.find((item) => item.market === picked.market && item.code === picked.code)
    : undefined
  const available = side === 'sell' ? (position?.available ?? 0) : 0
  const t1Locked =
    side === 'sell' && position
      ? (position.t1_locked ??
        (position.market === 'A' && position.shares > position.available
          ? position.shares - position.available
          : 0))
      : 0
  const sellHint =
    side !== 'sell' || !picked
      ? ''
      : !position
        ? '还没有这只票的持仓'
        : t1Locked > 0
          ? `今天买入的 ${t1Locked.toLocaleString()} 股，T+1 明天可卖`
          : ''
  const cash = account.available_cash ?? account.cash ?? 0
  const frozenCash = account.frozen_cash ?? 0
  const quotePrice = picked?.price ?? null
  const priceValue = price ?? 0
  const sharesValue = shares ?? 0
  const market = picked?.market ?? 'A'
  const lot = lotSize(market)
  const amount = priceValue > 0 && sharesValue > 0 ? round2(priceValue * sharesValue) : 0
  const fee = amount > 0 ? calcFee(amount, side, account) : 0
  const total = side === 'buy' ? round2(amount + fee) : round2(amount - fee)
  const canQuick = Boolean(picked) && priceValue > 0
  const maxBuy = canQuick ? maxBuyShares(cash, priceValue, account.buy_fee_rate, market) : 0
  const qBuy1 = canQuick ? quickBuyShares(cash, priceValue, account.buy_fee_rate, market, 0.25) : 0
  const qBuy2 = canQuick ? quickBuyShares(cash, priceValue, account.buy_fee_rate, market, 0.5) : 0
  const qSell1 = quickSellShares(available, market, 0.25)
  const qSell2 = quickSellShares(available, market, 0.5)
  const qSellAll = quickSellShares(available, market, 1)
  // 限价委托：买现价 ≤ 限价、卖现价 ≥ 限价立即成交；否则挂单（行情取不到先挂单）
  const orderPending =
    quotePrice == null
      ? true
      : side === 'buy'
        ? priceValue < quotePrice - 1e-9
        : priceValue > quotePrice + 1e-9
  const deviationPct =
    quotePrice != null && quotePrice > 0 && priceValue > 0
      ? round2(((priceValue - quotePrice) / quotePrice) * 100)
      : null
  const limitUp = picked?.limitUp ?? null
  const limitDown = picked?.limitDown ?? null
  const limitWarn =
    priceValue > 0 && limitUp != null && priceValue > limitUp + 1e-9
      ? `高于涨停价 ${limitUp.toFixed(2)}（仅提示，不拦单）`
      : priceValue > 0 && limitDown != null && priceValue < limitDown - 1e-9
        ? `低于跌停价 ${limitDown.toFixed(2)}（仅提示，不拦单）`
        : ''
  const submitLabel =
    sharesValue > 0 && amount > 0
      ? `${orderPending ? '挂单' : ''}${side === 'buy' ? '买入' : '卖出'} ${sharesValue.toLocaleString()} 股 · 预估 ${yuan(total)}`
      : side === 'buy'
        ? '买入'
        : '卖出'

  const recordSummary = [reasonTag, horizon.trim(), invalidation.trim()].filter(Boolean).join(' · ')

  const toggleConfirmOn = (checked: boolean) => {
    setConfirmOn(checked)
    try {
      window.localStorage.setItem(CONFIRM_KEY, checked ? '1' : '0')
    } catch {
      // 隐私模式写不进 localStorage 也不挡下单
    }
  }

  const applyFraction = (fraction: number) => {
    if (!canQuick) return
    if (side === 'buy') setShares(quickBuyShares(cash, priceValue, account.buy_fee_rate, market, fraction))
    else setShares(quickSellShares(available, market, fraction))
  }

  const followPrice = () => {
    if (quotePrice == null) return
    markPriceTouched(false)
    setPrice(quotePrice)
  }

  const validate = (): string | null => {
    if (!picked) return '先选一只股票'
    if (!(priceValue > 0)) return '填一个大于 0 的价格'
    if (!(sharesValue > 0)) return '填一个大于 0 的股数'
    if (market === 'A' && Math.abs(sharesValue % 100) > 1e-6) return 'A 股数量要 100 股的整数倍'
    if (Math.abs(sharesValue - Math.round(sharesValue)) > 1e-6) return '股数要整数'
    if (side === 'buy') {
      if (total > cash + 0.005) {
        const frozen = frozenCash > 0 ? `（挂单冻结 ${yuan(frozenCash)}）` : ''
        return `可用资金不够：需要 ${yuan(total)}，可用 ${yuan(cash)}${frozen}`
      }
    } else if (sharesValue > available + 1e-6) {
      const why = t1Locked > 0 ? '（当日买入 T+1 不可卖）' : position && position.shares > available ? '（含挂单冻结）' : ''
      return `超过可卖 ${available.toLocaleString()} 股${why}`
    }
    return null
  }

  const doSubmit = async () => {
    if (!picked) return
    setSubmitting(true)
    try {
      const order = await api.trainingOrderCreate({
        market: picked.market,
        code: picked.code,
        name: picked.name,
        side,
        price: priceValue,
        shares: sharesValue,
        reason_tag: reasonTag,
        horizon: horizon.trim(),
        invalidation: invalidation.trim(),
      })
      if (order.status === 'filled') {
        const filled = order.filled_price ?? order.price
        message.success(
          `已成交：${side === 'buy' ? '买入' : '卖出'} ${sharesValue.toLocaleString()} 股 · 成交价 ${filled.toFixed(2)}`,
        )
      } else {
        message.success(
          `已挂单：${side === 'buy' ? '买入' : '卖出'} ${sharesValue.toLocaleString()} 股 @ ${priceValue.toFixed(2)}，可在下方「委托」查看或撤单`,
        )
      }
      setShares(null)
      setReasonTag('')
      setHorizon('')
      setInvalidation('')
      onDone()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '委托没成')
    } finally {
      setSubmitting(false)
    }
  }

  const submit = () => {
    const problem = validate()
    if (problem) {
      message.warning(problem)
      return
    }
    if (!picked) return
    const sideText = side === 'buy' ? '买入' : '卖出'
    const confirmOrder = () => {
      const brief = `${picked.name || picked.code}（${picked.code}） ${sharesValue.toLocaleString()} 股 · ${side === 'buy' ? '预估 ' : '预估到手 '}${yuan(total)}（含费用 ${yuan(fee)}）`
      modal.confirm({
        title: orderPending ? `确认挂单${sideText}？` : `确认${sideText}？`,
        content: orderPending
          ? `${brief} · 限价 ${priceValue.toFixed(2)}。现价${side === 'buy' ? ' ≤ ' : ' ≥ '}限价才成交，成交价按当时现价；撤单前冻结${side === 'buy' ? '资金' : '可卖'}，当日有效。`
          : `${brief} · 按现价 ${(quotePrice ?? priceValue).toFixed(2)} 成交`,
        okText: orderPending ? '挂单' : `${sideText} ${sharesValue.toLocaleString()} 股`,
        cancelText: '取消',
        onOk: () => doSubmit(),
      })
    }
    if (deviationPct != null && Math.abs(deviationPct) > 10) {
      modal.confirm({
        title: '价格和现价差得有点多',
        content: `现价 ${quotePrice!.toFixed(2)}，你填的是 ${priceValue.toFixed(2)}（偏离 ${deviationPct > 0 ? '+' : ''}${deviationPct}%）。确认不是手滑？这个价格${orderPending ? '会先挂单等成交' : `会按现价 ${quotePrice!.toFixed(2)} 成交`}。`,
        okText: '没填错，继续',
        cancelText: '改一下',
        onOk: () => {
          if (confirmOn) confirmOrder()
          else void doSubmit()
        },
      })
      return
    }
    if (confirmOn) confirmOrder()
    else void doSubmit()
  }

  const feeRate = side === 'buy' ? account.buy_fee_rate : account.sell_fee_rate

  return (
    <Card className="sim-order-card">
      <Segmented
        className="sim-order-tabs"
        value={side}
        options={[
          { label: '买入', value: 'buy' },
          { label: '卖出', value: 'sell' },
        ]}
        onChange={(value) => {
          setSide(value === 'sell' ? 'sell' : 'buy')
          setShares(null)
        }}
      />
      <div className="sim-field">
        <div className="sim-field-label">
          <span>股票</span>
          {picked ? (
            <button type="button" className="sim-link" onClick={resetPick}>
              换一只
            </button>
          ) : null}
        </div>
        {!picked ? (
          <>
            <Input.Search
              value={keyword}
              onChange={(event) => setKeyword(event.target.value)}
              onSearch={(value) => void search(value)}
              placeholder="代码 / 名称 / 拼音，例如 600519"
              loading={searching}
              allowClear
              size="small"
            />
            {hits.length ? (
              <div className="pick-list sim-hits">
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
                      {item.market === 'HK' ? ' · 港股' : ' · A股'}
                    </span>
                  </button>
                ))}
              </div>
            ) : null}
            {manualCode ? (
              <button type="button" className="pick-row" onClick={pickManual}>
                <strong>直接填代码 {manualCode}</strong>
                <span>{manualCode.length >= 6 ? '按 A 股' : '按港股（补 0 到 5 位）'}</span>
              </button>
            ) : null}
          </>
        ) : (
          <>
            <div className="sim-picked-line">
              <strong>{picked.name || picked.code}</strong>
              <span>
                {picked.code}
                {picked.market === 'HK' ? ' · 港股' : ' · A股'}
              </span>
              {picked.price != null ? (
                <span className={pnlClass(picked.changePct)}>
                  {picked.price.toFixed(2)}
                  {picked.changePct != null ? ' ' + signedPct(picked.changePct, 2) : ''}
                </span>
              ) : (
                <span>行情取不到</span>
              )}
            </div>
            {position ? (
              <div className="sim-pos-line">
                <span>
                  持仓 <b>{position.shares.toLocaleString()}</b> 股
                </span>
                <span>
                  可卖 <b>{position.available.toLocaleString()}</b>
                </span>
                <span>
                  成本 <b>{position.avg_cost == null ? '—' : position.avg_cost.toFixed(3)}</b>
                </span>
                <span className={pnlClass(position.pnl)}>
                  浮盈 {position.pnl == null ? '—' : signedMoney(position.pnl)}
                  {position.pnl_pct != null ? ` ${signedPct(position.pnl_pct, 2)}` : ''}
                </span>
              </div>
            ) : null}
          </>
        )}
      </div>

      <div className="sim-field">
        <div className="sim-field-label">
          <span>价格</span>
          {picked && quotePrice != null ? (
            <span className="sim-price-ref">
              {limitUp != null || limitDown != null ? (
                <span className="sim-limit-ref">
                  {limitUp != null ? `涨停 ${limitUp.toFixed(2)}` : ''}
                  {limitUp != null && limitDown != null ? ' · ' : ''}
                  {limitDown != null ? `跌停 ${limitDown.toFixed(2)}` : ''}
                </span>
              ) : null}
              <button
                type="button"
                className="sim-link"
                title="恢复跟随现价"
                onClick={followPrice}
              >
                {priceTouched ? '用现价 ' + quotePrice.toFixed(2) : '现价 ' + quotePrice.toFixed(2)}
              </button>
            </span>
          ) : (
            <span>{lot === 100 ? '100 股整数倍' : '1 股起'}</span>
          )}
        </div>
        <div className="sim-price-row">
          <InputNumber
            size="small"
            value={price}
            onChange={(value) => {
              const next = typeof value === 'number' ? value : null
              setPrice(next)
              markPriceTouched(true)
            }}
            min={0}
            step={0.01}
            precision={2}
            placeholder="限价"
            style={{ width: '100%' }}
          />
          <span className="sim-lot-note">步进 0.01</span>
        </div>
        {limitWarn ? <div className="sim-limit-warn">{limitWarn}</div> : null}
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
          placeholder={side === 'buy' ? '买入股数' : '卖出股数'}
          style={{ width: '100%' }}
        />
        <div className="sim-quick">
          {side === 'buy' ? (
            <>
              <button type="button" disabled={!canQuick || qBuy1 < lot} onClick={() => applyFraction(0.25)}>
                1/4
              </button>
              <button type="button" disabled={!canQuick || qBuy2 < lot} onClick={() => applyFraction(0.5)}>
                1/2
              </button>
              <button type="button" disabled={!canQuick || maxBuy < lot} onClick={() => applyFraction(1)}>
                全仓
              </button>
            </>
          ) : (
            <>
              <button type="button" disabled={qSell1 < lot} onClick={() => applyFraction(0.25)}>
                1/4
              </button>
              <button type="button" disabled={qSell2 < lot} onClick={() => applyFraction(0.5)}>
                1/2
              </button>
              <button type="button" disabled={qSellAll < lot} onClick={() => applyFraction(1)}>
                全部
              </button>
            </>
          )}
          <span className="sim-quick-sep" aria-hidden="true" />
          {[100, 500, 1000].map((lotShares) => (
            <button
              type="button"
              key={lotShares}
              disabled={side === 'buy' ? !canQuick || maxBuy < lotShares : available < lotShares}
              title={side === 'buy' ? `买 ${lotShares} 股` : `卖 ${lotShares} 股`}
              onClick={() => setShares(lotShares)}
            >
              {lotShares}股
            </button>
          ))}
        </div>
      </div>

      <div className="sim-info-line">
        <span>{side === 'sell' ? '可卖数量' : '可用资金'}</span>
        <strong>
          {side === 'sell' ? `${available.toLocaleString()} 股` : yuan(cash)}
        </strong>
      </div>
      {side === 'buy' && frozenCash > 0 ? (
        <div className="sim-info-hint">挂单冻结 {yuan(frozenCash)}</div>
      ) : null}
      {sellHint ? <div className="sim-info-hint">{sellHint}</div> : null}
      <div className="sim-info-line">
        <span>预估金额</span>
        <strong>{amount > 0 ? yuan(amount) : '—'}</strong>
      </div>
      <div className="sim-info-line">
        <span>预估费用（{ratePct(feeRate)}）</span>
        <strong>{amount > 0 ? yuan(fee) : '—'}</strong>
      </div>

      <button
        type="button"
        className="sim-more-toggle"
        aria-expanded={moreOpen}
        onClick={() => setMoreOpen((open) => !open)}
      >
        <span>记录（选填）</span>
        <span className="sim-more-text">
          {recordSummary || '理由 / 计划持有 / 失效条件'} {moreOpen ? '▴' : '▾'}
        </span>
      </button>
      {moreOpen ? (
        <div className="sim-more-fields">
          <div className="sim-field">
            <div className="sim-field-label">
              <span>理由标签（选填）</span>
              {reasonTag ? <span>{reasonTag}</span> : null}
            </div>
            <div className="sim-tags">
              {REASON_TAGS.map((tag) => (
                <button
                  type="button"
                  key={tag}
                  className={'sim-tag' + (reasonTag === tag ? ' on' : '')}
                  onClick={() => setReasonTag((prev) => (prev === tag ? '' : tag))}
                >
                  {tag}
                </button>
              ))}
            </div>
          </div>
          <Input
            size="small"
            value={horizon}
            onChange={(event) => setHorizon(event.target.value)}
            placeholder="计划持有（选填），例如 3 个月"
            maxLength={60}
          />
          <Input
            size="small"
            value={invalidation}
            onChange={(event) => setInvalidation(event.target.value)}
            placeholder="失效条件（选填），例如 跌破成本 20%"
            maxLength={120}
          />
        </div>
      ) : null}

      <div className="sim-confirm-row">
        <Checkbox checked={confirmOn} onChange={(event) => toggleConfirmOn(event.target.checked)}>
          下单前确认
        </Checkbox>
        <span className="sim-confirm-hint">
          {confirmOn ? '关掉可直接提交' : '偏离 >10% 仍会确认'}
        </span>
      </div>

      <Button
        type="primary"
        className="sim-submit"
        loading={submitting}
        disabled={!picked}
        onClick={submit}
      >
        {submitLabel}
      </Button>
    </Card>
  )
}
