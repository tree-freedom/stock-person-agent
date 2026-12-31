import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { App, Button, Card, Input, Select } from 'antd'
import { PlusOutlined } from '@ant-design/icons'
import { api } from '../api'
import { dateTime, pct } from '../format'
import type {
  ReitSource,
  ReitValuationPayload,
  ReitValuationProfile,
  ReitValuationResult,
  ReitValuationScenarioInput,
  Security,
} from '../types'

/** 公募 REIT 的个股页才显示「估值测算」；普通股票、ETF 不显示。 */
export function isReitIndustry(industry: string | null | undefined): boolean {
  return (industry ?? '').trim().toUpperCase() === 'REIT'
}

interface Props {
  security: Pick<Security, 'id' | 'code' | 'name' | 'industry' | 'market'>
  reitType?: string
  latestPrice: number | null
  latestQuoteAt: string | null
}

type SourceKey = 'maturity_year' | 'scenarios' | 'discount_range' | 'default_buy_price'
type SourceKind = 'manual' | 'announcement' | 'quote'

interface SourceDraft {
  kind: SourceKind
  note: string
  title: string
  url: string
  as_of: string
}

type SourceDrafts = Record<SourceKey, SourceDraft>

interface RowDraft {
  year: string
  cashflow: string
}

interface ScenarioDraft {
  key: string
  name: string
  rows: RowDraft[]
  terminalValue: string
}

const SOURCE_FIELDS: Array<{ key: SourceKey; label: string }> = [
  { key: 'maturity_year', label: '到期年' },
  { key: 'scenarios', label: '逐年现金流' },
  { key: 'discount_range', label: '折现率区间' },
  { key: 'default_buy_price', label: '买入价' },
]

const SOURCE_KIND_OPTIONS: Array<{ value: SourceKind; label: string }> = [
  { value: 'manual', label: '手填' },
  { value: 'announcement', label: '公告' },
  { value: 'quote', label: '行情' },
]

/** 目标年化默认三档：10%、8%、5%，可增删。 */
const DEFAULT_TARGETS = ['10', '8', '5']
const FALLBACK_TARGETS = [10, 8, 5]
const EXAMPLE_NOTICE = '调研假设、非事实、可改'

let draftSeq = 0
function nextDraftKey(): string {
  draftSeq += 1
  return 'reit-draft-' + draftSeq
}

function blankSource(): SourceDraft {
  return { kind: 'manual', note: '', title: '', url: '', as_of: '' }
}

function blankSources(): SourceDrafts {
  return {
    maturity_year: blankSource(),
    scenarios: blankSource(),
    discount_range: blankSource(),
    default_buy_price: blankSource(),
  }
}

function blankScenario(name = '基准'): ScenarioDraft {
  return { key: nextDraftKey(), name, rows: [{ year: '', cashflow: '' }], terminalValue: '' }
}

/** 行情时间给人看的写法：14 位数字 → YYYY-MM-DD HH:mm，8 位 → YYYY-MM-DD。 */
function readableQuoteTime(raw: string | null | undefined): string {
  const digits = (raw ?? '').replace(/\D/g, '')
  if (digits.length >= 14) {
    return digits.slice(0, 4) + '-' + digits.slice(4, 6) + '-' + digits.slice(6, 8) +
      ' ' + digits.slice(8, 10) + ':' + digits.slice(10, 12)
  }
  if (digits.length === 8) {
    return digits.slice(0, 4) + '-' + digits.slice(4, 6) + '-' + digits.slice(6, 8)
  }
  return (raw ?? '').trim()
}

function sourcesFromProfile(raw: Record<string, ReitSource | string> | undefined): SourceDrafts {
  const result = blankSources()
  for (const field of SOURCE_FIELDS) {
    const value = raw?.[field.key]
    if (value == null) continue
    if (typeof value === 'string') {
      result[field.key] = { ...blankSource(), note: value }
      continue
    }
    const kind: SourceKind = value.kind === 'announcement' || value.kind === 'quote'
      ? value.kind
      : 'manual'
    result[field.key] = {
      kind,
      note: String(value.note ?? ''),
      title: String(value.title ?? ''),
      url: String(value.url ?? ''),
      as_of: String(value.as_of ?? ''),
    }
  }
  return result
}

/** 按接口要求的格式存：公告带标题和链接，行情带行情时间，手填带备注。 */
function sourcesPayload(sources: SourceDrafts): Record<string, ReitSource> {
  const out: Record<string, ReitSource> = {}
  for (const field of SOURCE_FIELDS) {
    const item = sources[field.key]
    if (item.kind === 'announcement') {
      out[field.key] = {
        kind: 'announcement',
        title: item.title.trim(),
        url: item.url.trim(),
        note: item.note.trim(),
      }
    } else if (item.kind === 'quote') {
      out[field.key] = {
        kind: 'quote',
        as_of: item.as_of.trim(),
        note: item.note.trim(),
      }
    } else {
      out[field.key] = { kind: 'manual', note: item.note.trim() }
    }
  }
  return out
}

function scenariosFromProfile(items: ReitValuationScenarioInput[]): ScenarioDraft[] {
  if (!items.length) return [blankScenario()]
  return items.map((item) => {
    const years = item.years ?? []
    const cashflows = item.cashflows ?? []
    const count = Math.max(years.length, cashflows.length)
    const rows: RowDraft[] = []
    for (let index = 0; index < count; index += 1) {
      rows.push({
        year: years[index] != null ? String(years[index]) : '',
        cashflow: cashflows[index] != null ? String(cashflows[index]) : '',
      })
    }
    const terminal = item.terminal_value
    return {
      key: nextDraftKey(),
      name: item.name ?? '',
      rows: rows.length ? rows : [{ year: '', cashflow: '' }],
      terminalValue: terminal != null && terminal !== 0 ? String(terminal) : '',
    }
  })
}

function formatPrice(value: number): string {
  return value.toFixed(2)
}

export default function ReitValuationSection({ security, reitType = '', latestPrice, latestQuoteAt }: Props) {
  const { modal, message } = App.useApp()

  const [profileName, setProfileName] = useState('')
  const [loadedProfileId, setLoadedProfileId] = useState<number | null>(null)
  const [maturityYearText, setMaturityYearText] = useState('')
  const [scenarios, setScenarios] = useState<ScenarioDraft[]>(() => [blankScenario()])
  const [rateLowText, setRateLowText] = useState('7')
  const [rateHighText, setRateHighText] = useState('9')
  const [buyPriceText, setBuyPriceText] = useState('')
  const [targetTexts, setTargetTexts] = useState<string[]>(DEFAULT_TARGETS)
  const [sourceDrafts, setSourceDrafts] = useState<SourceDrafts>(blankSources)
  const [exampleNotice, setExampleNotice] = useState(false)

  const [profiles, setProfiles] = useState<ReitValuationProfile[]>([])
  const [result, setResult] = useState<ReitValuationResult | null>(null)
  const [errorText, setErrorText] = useState('')
  const [calculating, setCalculating] = useState(false)
  const [saving, setSaving] = useState(false)
  const [loadingExample, setLoadingExample] = useState(false)
  const requestSeq = useRef(0)

  const loadProfiles = useCallback(async () => {
    try {
      const payload = await api.reitValuationProfiles(security.id)
      setProfiles(payload.items ?? [])
    } catch {
      // 方案列表取不到不该挡住填假设
      setProfiles([])
    }
  }, [security.id])

  useEffect(() => { void loadProfiles() }, [loadProfiles])

  /** 用户改了任何一个输入：旧结果作废，等再点「按假设算」。 */
  const edited = () => {
    requestSeq.current += 1
    setResult(null)
    setErrorText('')
    setCalculating(false)
  }

  const missingLocal = useMemo(() => {
    const list: string[] = []
    if (!scenarios.length) {
      list.push('现金流情景')
    } else {
      let hasYears = false
      let hasCashflows = false
      for (const scenario of scenarios) {
        for (const row of scenario.rows) {
          if (row.year.trim()) hasYears = true
          if (row.cashflow.trim()) hasCashflows = true
        }
      }
      if (!hasYears) list.push('现金流年份')
      if (!hasCashflows) list.push('现金流')
    }
    return list
  }, [scenarios])

  const validTargets = (): number[] => {
    const values: number[] = []
    for (const raw of targetTexts) {
      const text = raw.trim()
      if (!text) continue
      const value = Number(text)
      if (Number.isFinite(value) && value > 0 && value < 100) values.push(value)
    }
    return values.length ? values : FALLBACK_TARGETS
  }

  /** 把表单整理成接口要的请求体；先把页面上能看出来不合法的指出来，不发假数据。 */
  const buildState = (): { payload?: ReitValuationPayload; error: string; missing: string[] } => {
    const errors: string[] = []
    const yearText = maturityYearText.trim()
    let maturityYear: number | null = null
    if (yearText) {
      const parsed = Number(yearText)
      if (!Number.isInteger(parsed)) errors.push('到期年要填整数')
      else maturityYear = parsed
    }
    const parseRate = (text: string, label: string): number | null => {
      const clean = text.trim()
      if (!clean) return null
      const value = Number(clean)
      if (!Number.isFinite(value)) {
        errors.push(label + '要填数字')
        return null
      }
      return value
    }
    const rateLow = parseRate(rateLowText, '折现率下限')
    const rateHigh = parseRate(rateHighText, '折现率上限')
    const buyText = buyPriceText.trim()
    let buyPrice: number | null = null
    if (buyText) {
      const value = Number(buyText)
      if (!Number.isFinite(value)) errors.push('买入价要填数字')
      else if (value <= 0) errors.push('买入价必须大于 0')
      else buyPrice = value
    }
    const targets: number[] = []
    for (const raw of targetTexts) {
      const text = raw.trim()
      if (!text) continue
      const value = Number(text)
      if (!Number.isFinite(value)) errors.push('目标年化要填数字：' + text)
      else if (value <= 0 || value >= 100) errors.push('目标年化要在 0 到 100 之间（不含两端）：' + text)
      else targets.push(value)
    }
    if (!targets.length && !errors.length) errors.push('目标年化至少填一档')

    const scenarioPayload: ReitValuationScenarioInput[] = []
    scenarios.forEach((draft, index) => {
      const label = draft.name.trim() || '第 ' + (index + 1) + ' 档情景'
      const years: number[] = []
      const cashflows: number[] = []
      let terminalValue: number | null = null
      const terminalText = draft.terminalValue.trim()
      if (terminalText) {
        const value = Number(terminalText)
        if (!Number.isFinite(value)) errors.push('情景「' + label + '」最后一年额外回收要填数字')
        else if (value < 0) errors.push('情景「' + label + '」最后一年额外回收不能小于 0')
        else terminalValue = value
      }
      draft.rows.forEach((row, rowIndex) => {
        const yearCell = row.year.trim()
        const cashCell = row.cashflow.trim()
        if (!yearCell && !cashCell) return
        const line = '情景「' + label + '」第 ' + (rowIndex + 1) + ' 行'
        if (!yearCell) { errors.push(line + '年份没填'); return }
        const yearValue = Number(yearCell)
        if (!Number.isInteger(yearValue)) { errors.push(line + '年份要填整数'); return }
        if (!cashCell) { errors.push(line + '现金流没填'); return }
        const cashValue = Number(cashCell)
        if (!Number.isFinite(cashValue)) { errors.push(line + '现金流要填数字'); return }
        if (cashValue <= 0) { errors.push(line + '现金流必须大于 0'); return }
        years.push(yearValue)
        cashflows.push(cashValue)
      })
      if (years.length || cashflows.length) {
        scenarioPayload.push({
          name: draft.name.trim(),
          years,
          cashflows,
          terminal_value: terminalValue ?? 0,
        })
      }
    })

    if (errors.length) return { error: errors.join('；'), missing: missingLocal }
    const payload: ReitValuationPayload = {
      security_id: security.id,
      name: profileName.trim(),
      maturity_year: maturityYear,
      scenarios: scenarioPayload,
      discount_rate_low: rateLow,
      discount_rate_high: rateHigh,
      default_buy_price: buyPrice,
      sources: sourcesPayload(sourceDrafts),
      target_returns: targets,
    }
    return { payload, error: '', missing: missingLocal }
  }

  const runCalculate = async (override?: ReitValuationPayload) => {
    let payload = override
    if (!payload) {
      const built = buildState()
      if (built.missing.length) {
        requestSeq.current += 1
        setResult(null)
        setErrorText('')
        return
      }
      if (built.error || !built.payload) {
        requestSeq.current += 1
        setResult(null)
        setErrorText(built.error || '假设没填完整')
        return
      }
      payload = built.payload
    }
    const seq = requestSeq.current + 1
    requestSeq.current = seq
    setCalculating(true)
    setErrorText('')
    try {
      const payloadResult = await api.reitValuationCalculate(payload)
      if (requestSeq.current !== seq) return
      setResult(payloadResult)
    } catch (err) {
      if (requestSeq.current !== seq) return
      setResult(null)
      setErrorText(err instanceof Error ? err.message : '这次没算出来，请检查假设')
    } finally {
      if (requestSeq.current === seq) setCalculating(false)
    }
  }

  const applyProfileToForm = (profile: ReitValuationProfile) => {
    requestSeq.current += 1
    setProfileName(profile.name || '')
    setLoadedProfileId(profile.id)
    setMaturityYearText(profile.maturity_year != null ? String(profile.maturity_year) : '')
    setScenarios(scenariosFromProfile(profile.scenarios ?? []))
    setRateLowText(profile.discount_rate_low != null ? String(profile.discount_rate_low) : '7')
    setRateHighText(profile.discount_rate_high != null ? String(profile.discount_rate_high) : '9')
    setBuyPriceText(profile.default_buy_price != null ? String(profile.default_buy_price) : '')
    setSourceDrafts(sourcesFromProfile(profile.sources))
    setResult(null)
    setErrorText('')
    setCalculating(false)
  }

  const payloadFromProfile = (profile: ReitValuationProfile): ReitValuationPayload => ({
    security_id: profile.security?.id ?? security.id,
    name: profile.name || '',
    maturity_year: profile.maturity_year,
    scenarios: (profile.scenarios ?? []).map((item) => ({
      name: item.name,
      years: item.years ?? [],
      cashflows: item.cashflows ?? [],
      terminal_value: item.terminal_value ?? 0,
    })),
    discount_rate_low: profile.discount_rate_low,
    discount_rate_high: profile.discount_rate_high,
    default_buy_price: profile.default_buy_price,
    sources: profile.sources ?? {},
    target_returns: validTargets(),
  })

  const openProfile = (profile: ReitValuationProfile) => {
    applyProfileToForm(profile)
    setExampleNotice(false)
    void runCalculate(payloadFromProfile(profile))
  }

  const loadExample = async () => {
    setLoadingExample(true)
    setErrorText('')
    try {
      const profile = await api.reitValuationLoadExample()
      applyProfileToForm(profile)
      setExampleNotice(true)
      await loadProfiles()
      await runCalculate(payloadFromProfile(profile))
    } catch (err) {
      const text = err instanceof Error ? err.message : '508001 示例没载入成功'
      setErrorText(text)
      message.error(text)
    } finally {
      setLoadingExample(false)
    }
  }

  const saveProfile = async (mode: 'create' | 'update') => {
    const built = buildState()
    if (built.missing.length) {
      const text = '还缺：' + built.missing.join('、')
      setErrorText(text)
      message.error(text)
      return
    }
    if (built.error || !built.payload) {
      const text = built.error || '假设没填完整'
      setErrorText(text)
      message.error(text)
      return
    }
    setSaving(true)
    setErrorText('')
    try {
      const saved = mode === 'update' && loadedProfileId != null
        ? await api.reitValuationUpdateProfile(loadedProfileId, built.payload)
        : await api.reitValuationCreateProfile(built.payload)
      setLoadedProfileId(saved.id)
      setProfileName(saved.name || '')
      await loadProfiles()
      message.success(mode === 'update' ? '方案已更新' : '方案已保存')
    } catch (err) {
      const text = err instanceof Error ? err.message : '方案没保存成功'
      setErrorText(text)
      message.error(text)
    } finally {
      setSaving(false)
    }
  }

  const confirmDelete = (profile: ReitValuationProfile) => {
    modal.confirm({
      title: '删除这个方案？',
      content: '「' + (profile.name || '未命名方案') + '」删掉后不能恢复。',
      okText: '删除',
      cancelText: '取消',
      okButtonProps: { danger: true },
      onOk: async () => {
        try {
          await api.reitValuationDeleteProfile(profile.id)
          if (loadedProfileId === profile.id) setLoadedProfileId(null)
          await loadProfiles()
          message.success('方案已删除')
        } catch (err) {
          message.error(err instanceof Error ? err.message : '方案没删成功')
        }
      },
    })
  }

  const updateScenarioName = (key: string, name: string) => {
    edited()
    setScenarios((items) => items.map((item) => (item.key === key ? { ...item, name } : item)))
  }

  const updateRow = (key: string, rowIndex: number, field: 'year' | 'cashflow', value: string) => {
    edited()
    setScenarios((items) => items.map((item) => {
      if (item.key !== key) return item
      return {
        ...item,
        rows: item.rows.map((row, index) => (index === rowIndex ? { ...row, [field]: value } : row)),
      }
    }))
  }

  const updateScenarioTerminal = (key: string, value: string) => {
    edited()
    setScenarios((items) => items.map((item) => (
      item.key === key ? { ...item, terminalValue: value } : item
    )))
  }

  const addRow = (key: string) => {
    edited()
    setScenarios((items) => items.map((item) => (
      item.key === key ? { ...item, rows: [...item.rows, { year: '', cashflow: '' }] } : item
    )))
  }

  const removeRow = (key: string, rowIndex: number) => {
    edited()
    setScenarios((items) => items.map((item) => (
      item.key === key && item.rows.length > 1
        ? { ...item, rows: item.rows.filter((_, index) => index !== rowIndex) }
        : item
    )))
  }

  const addScenario = () => {
    edited()
    setScenarios((items) => [...items, blankScenario('情景 ' + (items.length + 1))])
  }

  const removeScenario = (key: string) => {
    edited()
    setScenarios((items) => (items.length > 1 ? items.filter((item) => item.key !== key) : items))
  }

  const updateSource = (key: SourceKey, patch: Partial<SourceDraft>) => {
    edited()
    setSourceDrafts((items) => ({ ...items, [key]: { ...items[key], ...patch } }))
  }

  const useLatestPrice = () => {
    if (latestPrice == null) return
    const stamp = readableQuoteTime(latestQuoteAt)
    edited()
    setBuyPriceText(String(latestPrice))
    setSourceDrafts((items) => ({
      ...items,
      default_buy_price: {
        ...items.default_buy_price,
        kind: 'quote',
        as_of: stamp,
        note: '用现价 ' + latestPrice + ' 带入' + (stamp ? '，行情时间 ' + stamp : ''),
      },
    }))
  }

  const updateTarget = (index: number, value: string) => {
    edited()
    setTargetTexts((items) => items.map((item, i) => (i === index ? value : item)))
  }

  const addTarget = () => {
    edited()
    setTargetTexts((items) => [...items, ''])
  }

  const removeTarget = (index: number) => {
    edited()
    setTargetTexts((items) => (items.length > 1 ? items.filter((_, i) => i !== index) : items))
  }

  const resultReady = result?.ready === true
  const buyPriceUsed = resultReady ? result?.inputs?.default_buy_price ?? null : null
  const hasBuyPrice = buyPriceUsed != null
  const backendWarnings = (result?.warnings ?? []).filter((item) => !item.includes('买入价'))

  return (
    <section className="reit-valuation" aria-label="估值测算">
      <Card title="估值测算" className="reit-card" extra={<span className="card-extra-meta">公募 REIT · 按假设算账</span>}>
        <p className="reit-disclaimer">按你填的假设算出来的数，不构成投资建议</p>
        {reitType ? (
          <p className="reit-type-hint">REIT 类型：{reitType}（仅文字提示，不参与计算）</p>
        ) : null}
        <div className="reit-grid">
          <div className="reit-form">
            <div className="reit-toolbar">
              <div className="reit-name-row">
                <Input
                  value={profileName}
                  onChange={(event) => setProfileName(event.target.value)}
                  placeholder="方案名称，比如「508001 我的假设」"
                  aria-label="方案名称"
                  maxLength={128}
                />
                {loadedProfileId != null ? (
                  <>
                    <Button loading={saving} onClick={() => void saveProfile('update')}>更新方案</Button>
                    <Button type="text" onClick={() => void saveProfile('create')}>另存为新方案</Button>
                  </>
                ) : (
                  <Button loading={saving} onClick={() => void saveProfile('create')}>保存方案</Button>
                )}
              </div>
              <div className="reit-toolbar-actions">
                {security.code === '508001' ? (
                  <Button loading={loadingExample} onClick={() => void loadExample()}>载入 508001 示例</Button>
                ) : null}
              </div>
            </div>

            {exampleNotice ? (
              <div className="reit-example-note" role="note">
                <strong>{EXAMPLE_NOTICE}</strong>
                <span>508001 示例只是起步用的假设，不是事实，可以按你的想法改。</span>
              </div>
            ) : null}

            <div className="reit-field-grid">
              <label className="reit-field">
                <span>到期年（可选）</span>
                <Input
                  value={maturityYearText}
                  onChange={(event) => { edited(); setMaturityYearText(event.target.value) }}
                  inputMode="numeric"
                  placeholder="留空按情景年份算，如 2031"
                  aria-label="到期年"
                />
              </label>
              <label className="reit-field">
                <span>折现率下限（%）</span>
                <Input
                  value={rateLowText}
                  onChange={(event) => { edited(); setRateLowText(event.target.value) }}
                  inputMode="decimal"
                  aria-label="折现率区间下限"
                />
              </label>
              <label className="reit-field">
                <span>折现率上限（%）</span>
                <Input
                  value={rateHighText}
                  onChange={(event) => { edited(); setRateHighText(event.target.value) }}
                  inputMode="decimal"
                  aria-label="折现率区间上限"
                />
              </label>
              <label className="reit-field reit-field-wide">
                <span>买入价（元，可留空）</span>
                <div className="reit-buy-row">
                  <Input
                    value={buyPriceText}
                    onChange={(event) => { edited(); setBuyPriceText(event.target.value) }}
                    inputMode="decimal"
                    placeholder="留空只看现值区间和门槛价"
                    aria-label="买入价"
                  />
                  <Button
                    onClick={useLatestPrice}
                    disabled={latestPrice == null}
                    title={latestPrice == null ? '现价还没取到' : '把最新价填进买入价并记下行情时间'}
                  >
                    用现价
                  </Button>
                </div>
              </label>
            </div>

            <div className="reit-block">
              <div className="reit-block-head">
                <strong>目标年化（%）</strong>
                <Button type="text" size="small" icon={<PlusOutlined />} onClick={addTarget}>加一档</Button>
              </div>
              <div className="reit-targets">
                {targetTexts.map((text, index) => (
                  <span className="reit-target" key={index}>
                    <Input
                      value={text}
                      onChange={(event) => updateTarget(index, event.target.value)}
                      inputMode="decimal"
                      className="reit-target-input"
                      aria-label={'目标年化第 ' + (index + 1) + ' 档'}
                    />
                    <span className="reit-target-unit">%</span>
                    <Button
                      type="text"
                      size="small"
                      className="reit-mini-btn"
                      disabled={targetTexts.length <= 1}
                      onClick={() => removeTarget(index)}
                      aria-label={'删掉目标年化第 ' + (index + 1) + ' 档'}
                    >
                      删
                    </Button>
                  </span>
                ))}
              </div>
            </div>

            <div className="reit-block">
              <div className="reit-block-head">
                <strong>逐年现金流（元/份）</strong>
                <span className="reit-block-meta">每档可填最后一年额外回收（残值／退出价）；续期请自己加一档情景</span>
                <Button type="text" size="small" icon={<PlusOutlined />} onClick={addScenario}>加一档情景</Button>
              </div>
              {scenarios.map((scenario, scenarioIndex) => {
                const scenarioLabel = scenario.name.trim() || ('第 ' + (scenarioIndex + 1) + ' 档情景')
                return (
                  <div className="reit-scenario" key={scenario.key}>
                    <div className="reit-scenario-head">
                      <Input
                        value={scenario.name}
                        onChange={(event) => updateScenarioName(scenario.key, event.target.value)}
                        placeholder={'情景名称，如 中性'}
                        aria-label={'第 ' + (scenarioIndex + 1) + ' 档情景名称'}
                        maxLength={64}
                      />
                      <span className="reit-scenario-meta">第 {scenarioIndex + 1} 档</span>
                      <Button
                        type="text"
                        size="small"
                        className="reit-mini-btn"
                        disabled={scenarios.length <= 1}
                        onClick={() => removeScenario(scenario.key)}
                        aria-label={'删掉情景「' + scenarioLabel + '」'}
                      >
                        删情景
                      </Button>
                    </div>
                    <div className="reit-cash-table">
                      <div className="reit-cash-head"><span>年份</span><span>每年现金流</span><span /></div>
                      {scenario.rows.map((row, rowIndex) => (
                        <div className="reit-cash-row" key={rowIndex}>
                          <Input
                            value={row.year}
                            onChange={(event) => updateRow(scenario.key, rowIndex, 'year', event.target.value)}
                            inputMode="numeric"
                            aria-label={scenarioLabel + ' 第 ' + (rowIndex + 1) + ' 行年份'}
                          />
                          <Input
                            value={row.cashflow}
                            onChange={(event) => updateRow(scenario.key, rowIndex, 'cashflow', event.target.value)}
                            inputMode="decimal"
                            aria-label={scenarioLabel + ' 第 ' + (rowIndex + 1) + ' 行现金流'}
                          />
                          <Button
                            type="text"
                            size="small"
                            className="reit-mini-btn"
                            disabled={scenario.rows.length <= 1}
                            onClick={() => removeRow(scenario.key, rowIndex)}
                            aria-label={scenarioLabel + ' 删掉第 ' + (rowIndex + 1) + ' 行'}
                          >
                            删
                          </Button>
                        </div>
                      ))}
                    </div>
                    <Button type="text" size="small" icon={<PlusOutlined />} className="reit-add-row" onClick={() => addRow(scenario.key)}>加一年</Button>
                    <label className="reit-field reit-terminal-field">
                      <span>最后一年额外回收（可选）</span>
                      <Input
                        value={scenario.terminalValue}
                        onChange={(event) => updateScenarioTerminal(scenario.key, event.target.value)}
                        inputMode="decimal"
                        placeholder="期末残值或退出价，留空算 0"
                        aria-label={scenarioLabel + ' 最后一年额外回收'}
                      />
                    </label>
                  </div>
                )
              })}
            </div>

            <div className="reit-block">
              <div className="reit-block-head">
                <strong>来源备注</strong>
                <span className="reit-block-meta">公告要填标题和链接；行情要填行情时间</span>
              </div>
              <div className="reit-sources">
                {SOURCE_FIELDS.map((field) => {
                  const draft = sourceDrafts[field.key]
                  return (
                    <div className="reit-source" key={field.key}>
                      <div className="reit-source-head">
                        <span className="reit-source-label">{field.label}</span>
                        <Select
                          size="small"
                          className="reit-source-kind"
                          value={draft.kind}
                          options={SOURCE_KIND_OPTIONS}
                          onChange={(value) => updateSource(field.key, { kind: value })}
                          aria-label={field.label + '来源类型'}
                        />
                      </div>
                      {draft.kind === 'announcement' ? (
                        <div className="reit-source-fields">
                          <Input
                            size="small"
                            value={draft.title}
                            onChange={(event) => updateSource(field.key, { title: event.target.value })}
                            placeholder="公告标题"
                            aria-label={field.label + '公告标题'}
                          />
                          <Input
                            size="small"
                            value={draft.url}
                            onChange={(event) => updateSource(field.key, { url: event.target.value })}
                            placeholder="公告链接 https://…"
                            aria-label={field.label + '公告链接'}
                          />
                        </div>
                      ) : null}
                      {draft.kind === 'quote' ? (
                        <Input
                          size="small"
                          value={draft.as_of}
                          onChange={(event) => updateSource(field.key, { as_of: event.target.value })}
                          placeholder="行情时间，如 2026-12-30 15:00"
                          aria-label={field.label + '行情时间'}
                        />
                      ) : null}
                      <Input
                        size="small"
                        value={draft.note}
                        onChange={(event) => updateSource(field.key, { note: event.target.value })}
                        placeholder="备注（可不填）"
                        aria-label={field.label + '来源备注'}
                      />
                    </div>
                  )
                })}
              </div>
            </div>

            <div className="reit-actions">
              <Button loading={calculating} onClick={() => void runCalculate()}>按假设算</Button>
            </div>
          </div>

          <div className="reit-side">
            <section className="reit-result" aria-label="按假设算的现值区间">
              <div className="reit-result-head">
                <strong>按假设算的现值区间</strong>
                {resultReady && result?.created_at ? <span>算于 {dateTime(result.created_at)}</span> : null}
              </div>
              {errorText ? <div className="reit-error" role="alert">{errorText}</div> : null}
              {!resultReady ? (
                <>
                  {result && result.ready === false && result.message ? (
                    <div className="reit-missing">{result.message}</div>
                  ) : null}
                  {missingLocal.length ? (
                    <div className="reit-missing">还缺：{missingLocal.join('、')}</div>
                  ) : null}
                  {!errorText && !missingLocal.length ? (
                    <div className="reit-hint">填完假设后点「按假设算」，这里显示按假设算的现值区间。</div>
                  ) : null}
                </>
              ) : (
                <>
                  {!hasBuyPrice ? <div className="reit-warning">没填买入价，算不出实际年化</div> : null}
                  {backendWarnings.map((item) => (
                    <div className="reit-warning" key={item}>{item}</div>
                  ))}
                  <div className="reit-results">
                    {(result?.scenarios ?? []).map((scenario) => (
                      <div className="reit-result-row" key={scenario.name}>
                        <div className="reit-result-name">{scenario.name}</div>
                        <div className="reit-result-pv">
                          <span className="reit-result-label">现值区间</span>
                          <strong>
                            {formatPrice(scenario.present_value_range.low)} – {formatPrice(scenario.present_value_range.high)}
                          </strong>
                        </div>
                        {hasBuyPrice && scenario.irr_percent != null ? (
                          <div className="reit-result-line">
                            <span className="reit-result-label">实际年化</span>
                            <span>{pct(scenario.irr_percent, 2)}</span>
                          </div>
                        ) : null}
                        <div className="reit-result-line">
                          <span className="reit-result-label">门槛价</span>
                          <span className="reit-threshold-list">
                            {scenario.target_prices.map((item) => (
                              <span className="reit-threshold" key={item.target_return}>
                                <span className="reit-threshold-rate">年化 {pct(item.target_return, 1)}</span>{' '}
                                <strong>{formatPrice(item.max_price)}</strong>
                              </span>
                            ))}
                          </span>
                        </div>
                      </div>
                    ))}
                  </div>
                </>
              )}
            </section>

            <section className="reit-profiles" aria-label="我的方案">
              <div className="reit-profiles-head">
                <strong>我的方案</strong>
                <span>{profiles.length} 个</span>
              </div>
              {profiles.length ? (
                <div className="reit-profiles-list">
                  {profiles.map((profile) => (
                    <div className="reit-profile-row" key={profile.id}>
                      <div className="reit-profile-main">
                        <strong>{profile.name || '未命名方案'}</strong>
                        <span>
                          {profile.maturity_year ? '到期 ' + profile.maturity_year : '未填到期年'}
                          {' · '}{(profile.scenarios ?? []).length} 档情景
                          {' · 更新 '}{dateTime(profile.updated_at)}
                        </span>
                      </div>
                      <div className="reit-profile-actions">
                        <Button size="small" onClick={() => openProfile(profile)}>载入</Button>
                        <Button size="small" type="text" danger onClick={() => confirmDelete(profile)}>删除</Button>
                      </div>
                    </div>
                  ))}
                </div>
              ) : (
                <div className="reit-hint">还没有保存的方案：填好假设、起个名，点「保存方案」。</div>
              )}
            </section>
          </div>
        </div>
      </Card>
    </section>
  )
}
