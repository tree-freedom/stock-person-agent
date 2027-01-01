import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { Button, Empty, Grid, Input, Modal, Pagination, Segmented, Select, Skeleton, Space, Spin, Table, message } from 'antd'
import type { TableProps } from 'antd'
import { CloseOutlined, PlusOutlined, ReloadOutlined } from '@ant-design/icons'
import { api } from '../api'
import { isOwner, useAuth } from '../auth'
import { dateTime, pct, signedPct } from '../format'
import { pnlClass } from '../trainingShared'
import type {
  CriterionItem,
  CriterionSuggestion,
  DailyScreenItem,
  DailyScreenResponse,
  IndustryCandidates,
  ScreenerCondition,
  ScreenerFilterItem,
  ScreenerFilterResult,
  ScreenerMetric,
  ScreenerMoverItem,
  ScreenerMoversResult,
  ScreenerPreset,
  ScreenerResearchPreset,
  SecuritySearchItem,
  SentinelCandidateItem,
  SentinelSnapshot,
} from '../types'
import CorrectionModal, { REASON_EFFECT } from '../components/CorrectionModal'
import OfficialIndexCard from '../components/OfficialIndexCard'
import PoolFilter from '../components/PoolFilter'

type MetricKey = keyof SentinelSnapshot
type Mode = 'agent' | 'filter' | 'movers' | 'daily'
/** 结果区两种看法：卡片看得全，列表看得多。选择记在本地，下次还按这个来。 */
type View = 'card' | 'list'

function readView(): View {
  try {
    return localStorage.getItem('sentinel-view') === 'list' ? 'list' : 'card'
  } catch {
    return 'card'
  }
}

/** 一页九张卡：3×3 正好一屏，翻页看剩下的。 */
const CARD_PAGE = 9
/** 列表一页多少行：一行矮，一页能多放些。 */
const LIST_PAGE = 20
/** 自己筛的时候一次给多少张。 */
const POOL_LIMIT = 30
/** 榜单只取前 100 行：后端按榜单定义排好序，前端只在这 100 行里重排。 */
const MOVERS_LIMIT = 100
type MoverList = 'gainers' | 'losers' | 'turnover' | 'turnover_rate' | 'mega_cap' | 'dividend'
type MoverSortKey = 'price' | 'change_pct' | 'amount' | 'turnover_pct' | 'market_cap' | 'pe_ttm' | 'dividend_yield_pct'
/** 六个 P0 榜单：名字和接口的 list 值一一对应。 */
const MOVER_LISTS: { label: string; value: MoverList }[] = [
  { label: '涨幅榜', value: 'gainers' },
  { label: '跌幅榜', value: 'losers' },
  { label: '成交额榜', value: 'turnover' },
  { label: '换手率榜', value: 'turnover_rate' },
  { label: '大盘股', value: 'mega_cap' },
  { label: '高股息', value: 'dividend' },
]

/** 每日筛选的五条规则：和「红利筛选每日自动跑」共用同一张表、同一个页面。 */
const DAILY_RULES: { key: string; label: string; markets: ('A' | 'HK')[] }[] = [
  { key: 'dividend', label: '红利·条件一', markets: ['A', 'HK'] },
  { key: 'dividend_buyback', label: '红利·条件二', markets: ['A'] },
  { key: 'undervalued', label: '破净', markets: ['A', 'HK'] },
  { key: 'low_valuation', label: '低估值', markets: ['A', 'HK'] },
  { key: 'hk_cigar', label: '港股烟蒂', markets: ['HK'] },
]

/** 每套规则在表格里展示哪几个数：缺失显示「缺数据」，绝不显示成 0。 */
const DAILY_METRICS: Record<string, { key: string; label: string; unit: string; digits: number }[]> = {
  dividend: [
    { key: 'dividend_yield_pct', label: '股息率', unit: '%', digits: 2 },
    { key: 'pe_ttm', label: 'PE', unit: '', digits: 1 },
    { key: 'pb', label: 'PB', unit: '', digits: 2 },
  ],
  dividend_buyback: [
    { key: 'dividend_yield_pct', label: '股息率', unit: '%', digits: 2 },
    { key: 'buyback_yield_pct', label: '回购收益率', unit: '%', digits: 2 },
    { key: 'total_yield_pct', label: '合计回报', unit: '%', digits: 2 },
  ],
  undervalued: [
    { key: 'pb', label: 'PB', unit: '', digits: 2 },
    { key: 'pb_self', label: '自算PB', unit: '', digits: 2 },
    { key: 'pe_ttm', label: 'PE', unit: '', digits: 1 },
  ],
  low_valuation: [
    { key: 'pe_percentile_3y', label: 'PE三年分位', unit: '%', digits: 0 },
    { key: 'pe_ttm', label: 'PE', unit: '', digits: 1 },
    { key: 'pb', label: 'PB', unit: '', digits: 2 },
  ],
  hk_cigar: [
    { key: 'pb', label: 'PB', unit: '', digits: 2 },
    { key: 'mc_to_ncav', label: '市值/净资产', unit: '', digits: 2 },
    { key: 'adj_ncav_to_mc', label: '调整净资产/市值', unit: '', digits: 2 },
  ],
}

/** 一个快照数字：null / 非数字一律「缺数据」，不是 0。 */
function dailyMetricText(
  snapshot: Record<string, unknown>,
  metric: { key: string; label: string; unit: string; digits: number },
): { text: string; missing: boolean } {
  const raw = snapshot[metric.key]
  if (typeof raw !== 'number' || !Number.isFinite(raw)) return { text: '缺数据', missing: true }
  if (metric.unit === '%') return { text: pct(raw, metric.digits), missing: false }
  return { text: raw.toFixed(metric.digits) + (metric.unit ? ' ' + metric.unit : ''), missing: false }
}

/**
 * 卡片上「盯什么数字」：全部来自候选落库时带的快照，缺项显示 —。
 * 总市值库里是元，这里换算成亿再显示。
 */
const METRICS: { key: MetricKey; label: string; unit: string; digits: number; scale?: number }[] = [
  { key: 'pe_ttm', label: '市盈率', unit: ' 倍', digits: 1 },
  { key: 'pe_percentile_3y', label: 'PE 三年分位', unit: '%', digits: 0 },
  { key: 'total_yield_pct', label: '股东回报率', unit: '%', digits: 1 },
  { key: 'net_cash_to_cap_pct', label: '净现金/市值', unit: '%', digits: 1 },
  { key: 'debt_ratio', label: '负债率', unit: '%', digits: 0 },
  { key: 'ocf_per_share', label: '每股经营现金流', unit: ' 元', digits: 2 },
]

/** 总市值放在卡片头，不进指标区：7 项排 3 列会在最后一行剩一个孤项。 */
const MARKET_CAP: { key: MetricKey; label: string; unit: string; digits: number; scale?: number } = {
  key: 'market_cap', label: '总市值', unit: ' 亿', digits: 0, scale: 1e-8,
}

/** 自己筛出来的那一行：卡片上要显示的数字，从这里挑。 */
const POOL_SNAPSHOT_KEYS: MetricKey[] = [
  'price', 'pe_ttm', 'pb', 'pe_percentile_3y', 'pb_percentile_3y',
  'total_yield_pct', 'dividend_yield_pct', 'buyback_yield_pct',
  'net_cash_to_cap_pct', 'roe', 'roe_trend_3y', 'debt_ratio',
  'ocf_per_share', 'market_cap',
]

function formatMetric(value: number | null | undefined, metric: (typeof METRICS)[number]) {
  if (value == null || Number.isNaN(value)) return '—'
  // -999 是「这项没算出来」的哨兵值，不是真的负数
  if (value <= -900) return '—'
  const scaled = metric.scale ? value * metric.scale : value
  if (metric.unit === '%') return pct(scaled, metric.digits)
  return `${scaled.toFixed(metric.digits)}${metric.unit}`
}

/** 成交额这类金额：上亿写亿，上万写万，免得一列被长数字挤爆。 */
function formatAmount(value: number | null | undefined) {
  if (value == null || Number.isNaN(value)) return '—'
  if (Math.abs(value) >= 1e8) return (value / 1e8).toFixed(2) + ' 亿'
  if (Math.abs(value) >= 1e4) return (value / 1e4).toFixed(2) + ' 万'
  return value.toFixed(0)
}

/**
 * 库里留着好几次扫描，只看最新那次：旧名单不该和今天的混在一起。
 * A 股和港股可能不是同一天扫的，所以每个市场各看各的最新日期。
 */
function latestOnly(items: SentinelCandidateItem[]): SentinelCandidateItem[] {
  if (!items.length) return []
  const latest: Record<string, string> = {}
  for (const item of items) {
    if (!latest[item.market] || item.scan_date > latest[item.market]) {
      latest[item.market] = item.scan_date
    }
  }
  return items.filter((item) => item.scan_date === latest[item.market])
}

/**
 * 卡片右上角那个标记。
 * 配了模型时写「最像我买过的哪一只」——抽象分数不如一个名字；
 * 没配模型（或自己筛的那一路）写命中了我口径的几条——这部分不靠模型。
 */
function cardBadge(item: SentinelCandidateItem, mode: Mode, hasModel: boolean) {
  if (mode === 'agent' && hasModel) {
    if (!item.style_match) return { text: '像 —', title: '还没算出像不像你买过的' }
    const name = item.style_match.length > 6 ? item.style_match.slice(0, 6) + '…' : item.style_match
    return {
      text: '像 ' + name,
      title: `最像你买过的：${item.style_match}（${item.style_score} 分）`,
    }
  }
  if (!item.total) return { text: '—', title: '还没算命中我口径里的几条' }
  return {
    text: item.score + '/' + item.total,
    title: '命中我口径里的几条',
  }
}

/** 默认给一段能看的：市盈率不能是负的、不高于 15 倍、股息率不低于 3%。两个市场都有这几项。 */
const DEFAULT_CONDITIONS: ScreenerCondition[] = [
  { metric: 'pe_ttm', op: 'gt', value: 0 },
  { metric: 'pe_ttm', op: 'lte', value: 15 },
  { metric: 'dividend_yield_pct', op: 'gte', value: 3 },
]

/** 行业成分股一行的小字：面板里有的那几项数字，缺的跳过。 */
function industryRowFacts(
  row: Record<string, string | number | null>,
  columns: { key: string; label: string; unit: string }[],
) {
  const parts: string[] = []
  for (const col of columns) {
    if (col.key === 'code' || col.key === 'name') continue
    const value = row[col.key]
    if (typeof value !== 'number' || Number.isNaN(value)) continue
    if (col.unit === '%') {
      parts.push(col.label + ' ' + pct(value, 1))
      continue
    }
    const digits = col.unit === '个百分点' ? 1 : 2
    const suffix = col.unit ? ' ' + col.unit : ''
    parts.push(col.label + ' ' + value.toFixed(digits) + suffix)
  }
  return parts.length ? parts.join(' · ') : '—'
}

/** 自己筛出来的一行 → 卡片要的那份数据。 */
function poolItemToCard(row: ScreenerFilterItem, market: 'A' | 'HK'): SentinelCandidateItem {
  const snapshot: SentinelSnapshot = {}
  for (const key of POOL_SNAPSHOT_KEYS) {
    const value = row[key]
    if (typeof value === 'number' && Number.isFinite(value)) snapshot[key] = value
  }
  return {
    id: -1,
    scan_date: '',
    market,
    code: String(row.code ?? ''),
    name: String(row.name ?? ''),
    industry: String(row.industry ?? ''),
    rank: 0,
    score: Number(row.score ?? 0),
    total: Number(row.total ?? 0),
    hits: String(row.hits ?? '').split('、').filter(Boolean),
    snapshot,
    style_score: Number(row.style_score ?? 0),
    style_match: String(row.style_match ?? ''),
    feedback: null,
  }
}

/**
 * 今天：AI 按我的口径替我盯了整个市场，挑出值得看的票，一只票一张卡。
 * 没有符合条件的就空着——不凑数。
 *
 * 卡片上只有两个动作：深研（记一笔 + 跳个股页 + 真的发起研究，花钱的动作我自己点），
 * 不感兴趣（选一个事实理由，这只票 30 天内不再出现）。
 */
export default function SentinelTodayPage() {
  const navigate = useNavigate()
  const { me } = useAuth()
  const owner = isOwner(me)
  // 从「今天」的「去筛股」进来直接落在自己筛这一路
  const [search] = useSearchParams()
  const fromFilter = search.get('mode') === 'filter'
  // 从「市场榜单」链接进来直接落在榜单这一路
  const fromMovers = search.get('mode') === 'movers'
  // 从今天页「每日筛选」摘要进来直接落在每日筛选这一路
  const fromDaily = search.get('mode') === 'daily'
  const [items, setItems] = useState<SentinelCandidateItem[]>([])
  const [labels, setLabels] = useState<Record<string, string>>({})
  const [criteria, setCriteria] = useState<CriterionItem[]>([])
  // 三条路：按口径排名；自己现场组合条件筛；按固定榜单看全市场
  const [mode, setMode] = useState<Mode>(
    fromFilter ? 'filter' : fromMovers ? 'movers' : fromDaily ? 'daily' : 'agent',
  )
  // 卡片 / 列表：同一条名单，两种密度
  const [view, setView] = useState<View>(readView)
  // 分页 / 加载更多：桌面上翻页器，手机上滚到底自动续。
  // 数据真的按页向服务器取，所以加载态是真的，不是给个样子
  const [page, setPage] = useState(1)
  const [totalCount, setTotalCount] = useState(0)
  const [paging, setPaging] = useState(false)
  const [pagingError, setPagingError] = useState('')
  // 两个市场各自取到第几条：加载更多从这儿接着往下要
  // 服务端已经取到第几条：加载更多从这儿接着往下要
  const loadedRef = useRef(0)
  // 请求序号：后点的赢。先回来的旧那一页直接丢掉，不然数据和翻页器会打架
  const seqRef = useRef(0)
  const { useBreakpoint } = Grid
  const screens = useBreakpoint()
  // md 以下算手机：一屏放不下，用下拉加载比翻页器顺手
  const isPhone = !screens.md
  const [loading, setLoading] = useState(true)
  const [opening, setOpening] = useState('')
  // 正在纠正的那一张卡
  const [correcting, setCorrecting] = useState<SentinelCandidateItem | null>(null)
  const [busy, setBusy] = useState('')
  const [scanning, setScanning] = useState(false)
  // 空名单时点了「扫描一次」，等后端受理的那一两秒
  const [scanStarting, setScanStarting] = useState(false)
  // 上一次扫描出错的话要看得见，不然页面还显示着旧名单，像没事一样
  const [scanError, setScanError] = useState('')
  const wasScanning = useRef(false)

  // 自定义筛选：市场、条件、口径命中下限、筛出来的票
  const [market, setMarket] = useState<'A' | 'HK'>('A')
  const [metrics, setMetrics] = useState<ScreenerMetric[]>([])
  const [conditions, setConditions] = useState<ScreenerCondition[]>(() => (fromFilter ? DEFAULT_CONDITIONS : []))
  const [minHits, setMinHits] = useState(0)
  // 港股烟蒂研究口径：后端给的可编辑模板，不写进“我的预设”
  const [researchPresets, setResearchPresets] = useState<ScreenerResearchPreset[]>([])
  const [activeResearchPreset, setActiveResearchPreset] = useState('')
  const [sortKey, setSortKey] = useState('pe_percentile_3y')
  const [sortDescending, setSortDescending] = useState(false)
  const [poolItems, setPoolItems] = useState<SentinelCandidateItem[]>([])
  const [poolSteps, setPoolSteps] = useState<ScreenerFilterResult['steps']>([])
  const [poolLoading, setPoolLoading] = useState(false)
  const [poolBusy, setPoolBusy] = useState(false)
  const [poolError, setPoolError] = useState('')

  // 市场榜单：一次只看一个榜单、前 100 行；切走再切回同市场同榜单直接复用
  const [moverList, setMoverList] = useState<MoverList>('gainers')
  const [movers, setMovers] = useState<ScreenerMoversResult | null>(null)
  const [moverLoading, setMoverLoading] = useState(false)
  const [moverRefreshing, setMoverRefreshing] = useState(false)
  const [moverStage, setMoverStage] = useState('')
  const [moverError, setMoverError] = useState('')
  const [moverSort, setMoverSort] = useState<{ key: MoverSortKey; order: 'ascend' | 'descend' } | null>(null)
  const moverSeqRef = useRef(0)
  const moverKeyRef = useRef('')

  // 每日筛选：一条规则 × 一个市场；默认前 20，可展开全部
  const [dailyRule, setDailyRule] = useState('dividend')
  const [daily, setDaily] = useState<DailyScreenResponse | null>(null)
  const [dailyLoading, setDailyLoading] = useState(false)
  const [dailyError, setDailyError] = useState('')
  const [dailyExpanded, setDailyExpanded] = useState(false)
  const dailySeqRef = useRef(0)

  // 没有模型也能用：搜股、加自选、筛条件都是本地算的，只有「像谁」和一句话要模型
  const [hasModel, setHasModel] = useState(true)
  // 顶部搜一只
  const [keyword, setKeyword] = useState('')
  const [hits, setHits] = useState<SecuritySearchItem[]>([])
  const [searching, setSearching] = useState(false)
  // 这次会话里加过自选的（key = market:code）
  const [added, setAdded] = useState<Record<string, boolean>>({})
  const [addBusy, setAddBusy] = useState('')
  // 我存的筛选条件
  const [presets, setPresets] = useState<ScreenerPreset[]>([])
  const [logic, setLogic] = useState<'and' | 'or'>('and')
  const [defaultSort, setDefaultSort] = useState('pe_percentile_3y')
  const [presetOpen, setPresetOpen] = useState(false)
  const [presetName, setPresetName] = useState('')
  const [presetSaving, setPresetSaving] = useState(false)
  // 行业：选一个一级行业看成分股
  const [industries, setIndustries] = useState<{ level1: string; count: number }[]>([])
  const [industry, setIndustry] = useState('')
  const [industryData, setIndustryData] = useState<IndustryCandidates | null>(null)
  const [industryLoading, setIndustryLoading] = useState(false)

  const pageSize = view === 'list' ? LIST_PAGE : CARD_PAGE

  /**
   * 取一页候选。两个市场在服务端已经排成一个名次，所以一页就是一次请求，页码和总数对得上。
   * replace=true 换掉当前页（桌面翻页、重扫后自己刷新），false 往后接（手机加载更多）。
   */
  const fetchCandidates = useCallback(
    async (size: number, offset: number, replace: boolean) => {
      const seq = seqRef.current + 1
      seqRef.current = seq
      setPaging(true)
      setPagingError('')
      try {
        const page = await api.sentinelCandidates('ALL', size, 'agent', offset)
        if (seq !== seqRef.current) return
        const fresh = latestOnly(page.items)
        // 以这一页在服务端的位置为准：显示上少一两行也不会把后面的行漏掉
        loadedRef.current = offset + page.items.length
        setTotalCount(page.total)
        setItems((prev) => (replace ? fresh : [...prev, ...fresh]))
      } catch (error) {
        // 取失败要看得见：不然空着跟「已经到底了」长得一样
        if (seq === seqRef.current) {
          setPagingError(error instanceof Error ? error.message : '这一页没取到')
        }
      } finally {
        if (seq === seqRef.current) setPaging(false)
      }
    },
    [],
  )

  /** silent：重扫跑完后悄悄换掉卡片，不闪骨架屏、不打断我正在看的那张。 */
  const load = useCallback(
    async (silent = false) => {
      if (!silent) setLoading(true)
      try {
        const criteriaRows = await api.criteria().catch(
          () => ({ items: [] as CriterionItem[], suggestions: [] as CriterionSuggestion[] }),
        )
        setLabels(Object.fromEntries(criteriaRows.items.map((row) => [row.tag_key, row.label])))
        setCriteria(criteriaRows.items)
        setPage(1)
        await fetchCandidates(pageSize, 0, true)
      } catch (error) {
        if (!silent) message.error(error instanceof Error ? error.message : '加载失败')
      } finally {
        if (!silent) setLoading(false)
      }
    },
    [fetchCandidates, pageSize],
  )

  useEffect(() => { void load() }, [load])

  /**
   * 改完口径后台会重扫一遍今天的推荐。这里静默盯着状态：
   * 跑完自己把卡片换掉，跑的过程中只给一行提示。
   */
  useEffect(() => {
    let alive = true
    const check = async () => {
      if (document.hidden) return
      const status = await api.sentinelScanStatus().catch(() => null)
      if (!alive || !status) return
      setScanning(status.running)
      setScanError(status.error ?? '')
      if (wasScanning.current && !status.running) await load(true)
      wasScanning.current = status.running
    }
    void check()
    const timer = setInterval(() => { void check() }, 3000)
    return () => {
      alive = false
      clearInterval(timer)
    }
  }, [load])

  /**
   * 空名单时手动发起一次扫描：两个市场各发一次，第二个自动排队。
   * 跑完不用自己刷新——上面那条轮询看到 running 变 false 会自己 load。
   */
  const startScan = useCallback(async () => {
    if (!owner || scanStarting) return
    setScanStarting(true)
    try {
      await api.sentinelScan('A')
      await api.sentinelScan('HK')
      setScanning(true)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '发起扫描失败')
    } finally {
      setScanStarting(false)
    }
  }, [owner, scanStarting])

  /** 自己筛：先拿这个市场能用的指标和默认排序。 */
  useEffect(() => {
    if (mode !== 'filter') return
    let alive = true
    const setup = async () => {
      const catalog = await api.screenerMetrics(market).catch(() => null)
      if (!alive || !catalog) return
      setMetrics(catalog.metrics)
      setDefaultSort(catalog.default_sort)
      setResearchPresets(catalog.research_presets ?? [])
    }
    void setup()
    return () => { alive = false }
  }, [mode, market])

  /** 有没有配研究模型：没配就把要模型的两样（一句话、像谁）藏起来，其余照常。 */
  useEffect(() => {
    api.health()
      .then((payload) => setHasModel(payload.ark_configured))
      .catch(() => setHasModel(true))
  }, [])

  /** 我存的筛选条件。 */
  useEffect(() => {
    api.screenerPresets()
      .then((payload) => setPresets(payload.items))
      .catch(() => null)
  }, [])

  /** 行业清单：一级行业按成分股数从多到少。 */
  useEffect(() => {
    if (mode !== 'filter') return
    let alive = true
    setIndustry('')
    setIndustryData(null)
    api.industries(market)
      .then((catalog) => {
        if (!alive) return
        const totals: Record<string, number> = {}
        for (const row of catalog.items) {
          if (!row.level1) continue
          totals[row.level1] = (totals[row.level1] ?? 0) + row.count
        }
        setIndustries(
          Object.entries(totals)
            .map(([level1, count]) => ({ level1, count }))
            .sort((a, b) => b.count - a.count),
        )
      })
      .catch(() => null)
    return () => { alive = false }
  }, [mode, market])

  /**
   * 筛：纯计算，改条件立刻回。
   * 面板还没拉好时后端会说「还没好」——那就先起一次后台拉数，等好了再筛。
   */
  const runFilter = useCallback(async () => {
    if (!conditions.length) return
    setPoolLoading(true)
    setPoolBusy(false)
    setPoolError('')
    const knownSort = metrics.some((metric) => metric.key === sortKey)
    const activeSort = knownSort ? sortKey : defaultSort
    const sortMetric = metrics.find((metric) => metric.key === activeSort)
    const activeDescending = knownSort ? sortDescending : sortMetric?.better === 'high'
    try {
      for (let attempt = 0; attempt < 3; attempt++) {
        const result = await api.screenerFilter({
          market,
          conditions,
          logic,
          sort: activeSort,
          descending: activeDescending,
          limit: POOL_LIMIT,
          min_hits: minHits,
        })
        if (result.ready) {
          setPoolItems(result.items.map((row) => poolItemToCard(row, market)))
          setPoolSteps(result.steps ?? [])
          return
        }
        setPoolBusy(true)
        await api.screenerPanelStart(market).catch(() => null)
        for (let tick = 0; tick < 120; tick++) {
          const state = await api.screenerPanel(market).catch(() => null)
          if (!state || state.status !== 'building') break
          await new Promise((resolve) => setTimeout(resolve, 1500))
        }
        setPoolBusy(false)
      }
      setPoolError('这次没筛出来，换个条件再试')
    } catch (error) {
      setPoolError(error instanceof Error ? error.message : '筛不出来')
    } finally {
      setPoolLoading(false)
    }
  }, [market, conditions, logic, minHits, sortKey, sortDescending, metrics, defaultSort])

  useEffect(() => {
    if (mode !== 'filter') return
    const timer = setTimeout(() => { void runFilter() }, 250)
    return () => clearTimeout(timer)
  }, [mode, runFilter])

  /** 面板建完没：还在拉就轮询进度（阶段写进页面），返回最后一次状态。 */
  const waitPanel = useCallback(async (seq: number) => {
    let state: { status: string; stage?: string; error?: string } | null = null
    for (let tick = 0; tick < 120; tick++) {
      state = await api.screenerPanel(market).catch(() => null)
      if (seq !== moverSeqRef.current) return null
      if (!state || state.status !== 'building') break
      if (state.stage) setMoverStage(state.stage)
      await new Promise((resolve) => setTimeout(resolve, 1500))
    }
    return state
  }, [market])

  /**
   * 拉榜单：面板还没拉好就等它建完再拉一次。
   * refresh=true 时先强制重建面板（缓存可能已是半小时前的），等新面板好了再重拉。
   */
  const loadMovers = useCallback(async (refresh = false) => {
    const key = market + ':' + moverList
    const seq = moverSeqRef.current + 1
    moverSeqRef.current = seq
    setMoverError('')
    setMoverSort(null)
    setMoverStage('')
    if (refresh) {
      setMoverRefreshing(true)
    } else {
      setMoverLoading(true)
      setMovers(null)
      moverKeyRef.current = ''
    }
    try {
      if (refresh) {
        await api.screenerPanelStart(market, true).catch(() => null)
        const state = await waitPanel(seq)
        if (!state || seq !== moverSeqRef.current) return
        if (state.status === 'failed') {
          setMoverError('刷新失败：' + (state.error || '数据没拉起来'))
          return
        }
      }
      let result = await api.screenerMovers({ market, list: moverList, limit: MOVERS_LIMIT })
      if (seq !== moverSeqRef.current) return
      if (!result.ready) {
        if (result.state?.stage) setMoverStage(result.state.stage)
        await new Promise((resolve) => setTimeout(resolve, 1500))
        const state = await waitPanel(seq)
        if (!state || seq !== moverSeqRef.current) return
        if (state.status === 'failed') {
          setMoverError('拉数据失败：' + (state.error || '稍后再试'))
          return
        }
        result = await api.screenerMovers({ market, list: moverList, limit: MOVERS_LIMIT })
        if (seq !== moverSeqRef.current) return
      }
      if (!result.ready) {
        setMoverError('全市场数据还没拉好，点刷新再试')
        return
      }
      moverKeyRef.current = key
      setMovers(result)
    } catch (error) {
      if (seq === moverSeqRef.current) {
        setMoverError(error instanceof Error ? error.message : '榜单没取到')
      }
    } finally {
      if (seq === moverSeqRef.current) {
        setMoverLoading(false)
        setMoverRefreshing(false)
        setMoverStage('')
      }
    }
  }, [market, moverList, waitPanel])

  // 进榜单 / 换市场 / 换榜单时拉一次；切走再切回同市场同榜单直接用上次的结果
  useEffect(() => {
    if (mode !== 'movers') return
    if (moverKeyRef.current === market + ':' + moverList) return
    void loadMovers()
  }, [mode, market, moverList, loadMovers])

  /** 每日筛选：按规则和市场取最新结果；展开全部时一次取 2000 条。 */
  const fetchDaily = useCallback(async (rule: string, mkt: 'A' | 'HK', expand: boolean) => {
    const seq = dailySeqRef.current + 1
    dailySeqRef.current = seq
    setDailyLoading(true)
    setDailyError('')
    try {
      const data = await api.dailyScreen(rule, mkt, expand ? 2000 : 20, 0)
      if (seq !== dailySeqRef.current) return
      setDaily(data)
    } catch (error) {
      if (seq === dailySeqRef.current) {
        setDailyError(error instanceof Error ? error.message : '每日筛选没取到')
      }
    } finally {
      if (seq === dailySeqRef.current) setDailyLoading(false)
    }
  }, [])

  // 进每日筛选 / 换规则 / 换市场 / 展开收起时拉一次
  useEffect(() => {
    if (mode !== 'daily') return
    void fetchDaily(dailyRule, market, dailyExpanded)
  }, [mode, dailyRule, market, dailyExpanded, fetchDaily])

  /** 点卡片进个股页。 */
  const open = async (item: SentinelCandidateItem) => {
    const key = `${item.market}:${item.code}`
    if (opening) return
    setOpening(key)
    try {
      const security = await api.openSecurity(item.market, item.code, item.industry)
      navigate(`/security/${security.id}`)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '打不开这只票')
      setOpening('')
    }
  }

  /** 深入研究：记下我的表态，进这只票的研究项目页；这一下就是批准，进去直接发起资料收集。 */
  const research = async (item: SentinelCandidateItem) => {
    const key = `${item.market}:${item.code}`
    if (busy) return
    setBusy(key)
    try {
      await api.sentinelFeedback({
        market: item.market,
        code: item.code,
        action: 'research',
        name: item.name,
        industry: item.industry,
        price: item.snapshot.price ?? null,
        scan_date: item.scan_date,
      })
      const security = await api.openSecurity(item.market, item.code, item.industry)
      setBusy('')
      navigate(`/study/${security.id}?collect=1&from=deep_research`)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '记不下这个表态')
      setBusy('')
    }
  }

  /** 每日筛选命中点「研究」：只在用户点的时候建研究项目并发起收集，不写候选表态。 */
  const researchDaily = async (item: DailyScreenItem) => {
    const key = `${item.market}:${item.code}`
    if (busy) return
    setBusy(key)
    try {
      const security = await api.openSecurity(item.market, item.code, item.industry ?? '')
      setBusy('')
      navigate(`/study/${security.id}?collect=1&from=daily_screen`)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '打不开这只票')
      setBusy('')
    }
  }

  /**
   * 不对：说一句话或选个理由。
   * 理由会真的改今天的名单（这只 / 这个行业往后排）；
   * 写的那句和当时那票的特征进档案——留着，不删。
   */
  const correct = async (item: SentinelCandidateItem, reason: string, text: string) => {
    const key = `${item.market}:${item.code}`
    setBusy(key)
    try {
      await api.sentinelFeedback({
        market: item.market,
        code: item.code,
        action: 'dismiss',
        reason,
        name: item.name,
        industry: item.industry,
        price: item.snapshot.price ?? null,
        scan_date: item.scan_date,
        text,
        snapshot: item.snapshot,
      })
      setItems((prev) => prev.filter((row) => row.id !== item.id))
      setPoolItems((prev) => prev.filter((row) => row.code !== item.code))
      // 只写一句话时后端记成「other」，这里也说真实后果
      message.success(REASON_EFFECT[reason] ?? REASON_EFFECT.other)
      void load(true)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '记不下这个表态')
    } finally {
      setBusy('')
    }
  }

  /** 用我的口径当条件：这个市场能评的几条，全都要满足。 */
  const useMyCriteria = () => {
    const available = new Set(metrics.map((metric) => metric.key))
    const mine = criteria
      .filter((row) => row.enabled && available.has(row.metric))
      .map((row) => ({ metric: row.metric, op: row.op, value: row.value }))
    if (mine.length) setConditions(mine)
  }

  /** 搜一只：走标的池，不走模型。 */
  const runSearch = async (value: string) => {
    const q = value.trim()
    if (!q) {
      setHits([])
      return
    }
    setSearching(true)
    try {
      const body = await api.securitiesSearch(q, 8)
      setHits(body.items)
      if (!body.items.length) message.info(body.ready ? '没找到这只票' : '标的池还没同步好')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '搜索失败')
    } finally {
      setSearching(false)
    }
  }

  /** 按代码打开个股页：搜出来的、行业里的都能走这条。 */
  const openByCode = async (marketCode: string, code: string, industryName = '') => {
    const key = marketCode + ':' + code
    if (opening) return
    setOpening(key)
    try {
      const security = await api.openSecurity(marketCode, code, industryName)
      navigate('/security/' + security.id)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '打不开这只票')
      setOpening('')
    }
  }

  /** 加自选：候选卡和行业行没有 security_id，先按代码建档再按 id 加，避免代码串市场。 */
  const addByCode = async (marketCode: string, code: string, industryName = '') => {
    const key = marketCode + ':' + code
    setAddBusy(key)
    try {
      const security = await api.openSecurity(marketCode, code, industryName)
      await api.watchlistAdd({ security_id: security.id })
      setAdded((prev) => ({ ...prev, [key]: true }))
      message.success('已加自选')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '加不进自选')
    } finally {
      setAddBusy('')
    }
  }

  /** 从搜索命中加自选：结果里有标的池 id，直接带上。 */
  const addHit = async (hit: SecuritySearchItem) => {
    const key = hit.market + ':' + hit.code
    if (hit.id == null) {
      await addByCode(hit.market, hit.code, hit.industry)
      return
    }
    setAddBusy(key)
    try {
      await api.watchlistAdd({ universe_id: hit.id })
      setAdded((prev) => ({ ...prev, [key]: true }))
      message.success('已加自选')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '加不进自选')
    } finally {
      setAddBusy('')
    }
  }

  /** 用一套存下来的条件：市场和条件一起换。 */
  const applyPreset = (preset: ScreenerPreset) => {
    setMarket(preset.market)
    setLogic(preset.logic)
    setConditions(preset.conditions)
    setSortKey(preset.sort)
    setSortDescending(preset.descending)
    setMinHits(0)
    setActiveResearchPreset('')
  }

  /** 用一套后端研究口径：载入可编辑条件和排序，不覆盖我的预设。 */
  const applyResearchPreset = (preset: ScreenerResearchPreset) => {
    setMarket('HK')
    setLogic(preset.logic)
    setConditions(preset.conditions)
    setSortKey(preset.sort)
    setSortDescending(preset.descending)
    setMinHits(0)
    setActiveResearchPreset(preset.key)
  }

  /** 换市场：恢复旧版默认（两个市场通用的 3 条条件，按 PE 三年分位升序）；研究口径另行点选。 */
  const switchMarket = (next: 'A' | 'HK') => {
    if (next === market) return
    setMarket(next)
    setConditions(DEFAULT_CONDITIONS)
    setMinHits(0)
    setSortKey('pe_percentile_3y')
    setSortDescending(false)
    setActiveResearchPreset('')
    setResearchPresets([])
  }

  const savePreset = async () => {
    const name = presetName.trim()
    if (!name) {
      message.warning('先起个名字')
      return
    }
    if (!conditions.length) {
      message.warning('先加一个条件')
      return
    }
    setPresetSaving(true)
    try {
      await api.screenerPresetCreate({
        name,
        market,
        conditions,
        logic,
        sort: sortKey,
        descending: sortDescending,
      })
      message.success('存好了')
      setPresetOpen(false)
      setPresetName('')
      const body = await api.screenerPresets()
      setPresets(body.items)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '存不下这套条件')
    } finally {
      setPresetSaving(false)
    }
  }

  const removePreset = async (preset: ScreenerPreset) => {
    try {
      await api.screenerPresetDelete(preset.id)
      setPresets((prev) => prev.filter((row) => row.id !== preset.id))
    } catch (error) {
      message.error(error instanceof Error ? error.message : '删不掉这套条件')
    }
  }

  /** 选一个行业看成分股：面板没拉好就等它建完再取。 */
  const loadIndustry = async (level1: string) => {
    if (!level1) {
      setIndustryData(null)
      return
    }
    setIndustryLoading(true)
    try {
      let result = await api.industryCandidates(market, level1)
      if (result.status === 'building') {
        for (let tick = 0; tick < 80; tick++) {
          await new Promise((resolve) => setTimeout(resolve, 1500))
          const state = await api.screenerPanel(market).catch(() => null)
          if (!state || state.status !== 'building') break
        }
        result = await api.industryCandidates(market, level1)
      }
      setIndustryData(result)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '这个行业没取到')
    } finally {
      setIndustryLoading(false)
    }
  }

  const changeView = (next: View) => {
    setView(next)
    try {
      localStorage.setItem('sentinel-view', next)
    } catch {
      // 存不了就只影响下次进来看到哪种：不影响这次
    }
  }

  /**
   * 列表视图：按 antd 表格的排法——有表头、数字右对齐、行间一条细线、
   * 悬停给反馈，动作放最右一列。手机窄，砍掉行业名和「像谁」。
   */
  const columns: TableProps<SentinelCandidateItem>['columns'] = [
    {
      title: '股票',
      key: 'name',
      render: (_: unknown, item: SentinelCandidateItem) => (
        <div className="sentinel-cell-name">
          <strong>{item.name}</strong>
          <span className="sentinel-cell-code">{item.code}</span>
          <span className="sentinel-cell-industry">{item.industry}</span>
        </div>
      ),
    },
    {
      title: '市盈率',
      key: 'pe',
      align: 'right',
      width: 76,
      render: (_: unknown, item: SentinelCandidateItem) =>
        formatMetric(item.snapshot.pe_ttm, METRICS[0]),
    },
    {
      title: 'PE 分位',
      key: 'percentile',
      align: 'right',
      width: 82,
      render: (_: unknown, item: SentinelCandidateItem) =>
        formatMetric(item.snapshot.pe_percentile_3y, METRICS[1]),
    },
    {
      title: '股东回报',
      key: 'yield',
      align: 'right',
      width: 92,
      responsive: ['md'],
      render: (_: unknown, item: SentinelCandidateItem) =>
        formatMetric(item.snapshot.total_yield_pct, METRICS[2]),
    },
    {
      title: hasModel ? '像谁' : '命中口径',
      key: 'match',
      responsive: ['lg'],
      render: (_: unknown, item: SentinelCandidateItem) => {
        const badge = cardBadge(item, mode, hasModel)
        return (
          <span className="sentinel-score" title={badge.title}>{badge.text}</span>
        )
      },
    },
    {
      title: '',
      key: 'action',
      align: 'right',
      width: 76,
      render: (_: unknown, item: SentinelCandidateItem) => {
        const key = item.market + ':' + item.code
        return (
          <Space size={0}>
            <Button
              type="text"
              size="small"
              icon={<PlusOutlined />}
              aria-label={'加自选：' + item.name}
              title={added[key] ? '已加自选' : '加自选'}
              disabled={addBusy === key || added[key]}
              onClick={(event) => {
                event.stopPropagation()
                void addByCode(item.market, item.code, item.industry)
              }}
            />
            <Button
              type="text"
              size="small"
              icon={<CloseOutlined />}
              aria-label={'不对：' + item.name}
              title="不对"
              disabled={busy === key}
              onClick={(event) => {
                event.stopPropagation()
                setCorrecting(item)
              }}
            />
          </Space>
        )
      },
    },
  ]

  /** 市场榜单列：9 列；表头点一下只在当前 100 行里重排，空值始终排最后。 */
  const moverColumns: TableProps<ScreenerMoverItem>['columns'] = [
    {
      title: '股票',
      key: 'name',
      render: (_: unknown, item: ScreenerMoverItem) => (
        <div className="sentinel-cell-name">
          <strong>{item.name}</strong>
          <span className="sentinel-cell-code">{item.code}</span>
          <span className="sentinel-cell-industry">{item.industry ?? ''}</span>
        </div>
      ),
    },
    {
      title: '现价',
      key: 'price',
      align: 'right',
      width: 78,
      sorter: true,
      sortDirections: ['descend', 'ascend'],
      sortOrder: moverSort?.key === 'price' ? moverSort.order : null,
      render: (_: unknown, item: ScreenerMoverItem) =>
        item.price == null || Number.isNaN(item.price) ? '—' : item.price.toFixed(2),
    },
    {
      title: '涨跌幅',
      key: 'change_pct',
      align: 'right',
      width: 84,
      sorter: true,
      sortDirections: ['descend', 'ascend'],
      sortOrder: moverSort?.key === 'change_pct' ? moverSort.order : null,
      render: (_: unknown, item: ScreenerMoverItem) => (
        <span className={pnlClass(item.change_pct)}>{signedPct(item.change_pct, 2)}</span>
      ),
    },
    {
      title: '成交额',
      key: 'amount',
      align: 'right',
      width: 94,
      sorter: true,
      sortDirections: ['descend', 'ascend'],
      sortOrder: moverSort?.key === 'amount' ? moverSort.order : null,
      render: (_: unknown, item: ScreenerMoverItem) => formatAmount(item.amount),
    },
    {
      title: '换手率',
      key: 'turnover_pct',
      align: 'right',
      width: 82,
      sorter: true,
      sortDirections: ['descend', 'ascend'],
      sortOrder: moverSort?.key === 'turnover_pct' ? moverSort.order : null,
      render: (_: unknown, item: ScreenerMoverItem) => pct(item.turnover_pct, 2),
    },
    {
      title: '总市值',
      key: 'market_cap',
      align: 'right',
      width: 92,
      sorter: true,
      sortDirections: ['descend', 'ascend'],
      sortOrder: moverSort?.key === 'market_cap' ? moverSort.order : null,
      render: (_: unknown, item: ScreenerMoverItem) => formatMetric(item.market_cap, MARKET_CAP),
    },
    {
      title: '市盈率(TTM)',
      key: 'pe_ttm',
      align: 'right',
      width: 100,
      sorter: true,
      sortDirections: ['descend', 'ascend'],
      sortOrder: moverSort?.key === 'pe_ttm' ? moverSort.order : null,
      render: (_: unknown, item: ScreenerMoverItem) => formatMetric(item.pe_ttm, METRICS[0]),
    },
    {
      title: '股息率',
      key: 'dividend_yield_pct',
      align: 'right',
      width: 76,
      sorter: true,
      sortDirections: ['descend', 'ascend'],
      sortOrder: moverSort?.key === 'dividend_yield_pct' ? moverSort.order : null,
      render: (_: unknown, item: ScreenerMoverItem) => pct(item.dividend_yield_pct, 2),
    },
    {
      title: '操作',
      key: 'action',
      align: 'right',
      width: 116,
      render: (_: unknown, item: ScreenerMoverItem) => {
        const key = item.market + ':' + item.code
        return (
          <span className="movers-acts">
            <button
              type="button"
              className="my-act"
              disabled={addBusy === key || added[key]}
              onClick={(event) => {
                event.stopPropagation()
                void addByCode(item.market, item.code, item.industry ?? '')
              }}
            >
              {added[key] ? '已加' : '加自选'}
            </button>
            <button
              type="button"
              className="my-act primary"
              onClick={(event) => {
                event.stopPropagation()
                navigate(
                  '/trade?market=' + item.market +
                  '&code=' + encodeURIComponent(item.code) +
                  '&name=' + encodeURIComponent(item.name) +
                  '&side=buy',
                )
              }}
            >
              交易
            </button>
          </span>
        )
      },
    },
  ]

  // 每日筛选表：名称 / 关键数据 / 标注 / 操作；列少、横向滚动兜底，三档宽度都不溢出
  const dailyColumns: TableProps<DailyScreenItem>['columns'] = [
    {
      title: '名称',
      key: 'name',
      width: 148,
      render: (_: unknown, item: DailyScreenItem) => (
        <div className="sentinel-cell-name">
          <strong>{item.name}</strong>
          <span className="sentinel-cell-code">{item.code}</span>
          <span className="sentinel-cell-industry">{item.industry ?? ''}</span>
        </div>
      ),
    },
    {
      title: '关键数据',
      key: 'metrics',
      render: (_: unknown, item: DailyScreenItem) => {
        const metrics = DAILY_METRICS[dailyRule] ?? []
        return (
          <span className="daily-cell-metrics">
            {metrics.map((metric) => {
              const shown = dailyMetricText(item.snapshot ?? {}, metric)
              return (
                <span
                  key={metric.key}
                  className={'daily-metric' + (shown.missing ? ' missing' : '')}
                >
                  {metric.label} {shown.text}
                </span>
              )
            })}
          </span>
        )
      },
    },
    {
      title: '标注',
      key: 'notes',
      width: 150,
      render: (_: unknown, item: DailyScreenItem) => {
        const notes = item.notes ?? []
        if (!notes.length) return <span className="daily-note-none">—</span>
        return (
          <span className="daily-cell-notes">
            {notes.map((note) => (
              <span
                key={note}
                className={
                  'daily-note' +
                  (note === '已在自选' || note === '已持仓' || note === '金融' ? ' tag' : ' warn')
                }
              >
                {note}
              </span>
            ))}
          </span>
        )
      },
    },
    {
      title: '操作',
      key: 'action',
      width: 190,
      render: (_: unknown, item: DailyScreenItem) => {
        const key = `${item.market}:${item.code}`
        return (
          <span className="daily-acts">
            <button
              type="button"
              className="my-act primary"
              onClick={(event) => {
                event.stopPropagation()
                void openByCode(item.market, item.code, item.industry ?? '')
              }}
            >
              看个股
            </button>
            <button
              type="button"
              className="my-act"
              disabled={busy === key}
              onClick={(event) => {
                event.stopPropagation()
                void researchDaily(item)
              }}
            >
              研究
            </button>
            <button
              type="button"
              className="my-act"
              disabled={addBusy === key || added[key]}
              onClick={(event) => {
                event.stopPropagation()
                void addByCode(item.market, item.code, item.industry ?? '')
              }}
            >
              {added[key] ? '已加' : '加自选'}
            </button>
          </span>
        )
      },
    },
  ]

  // 表头重排只在已取回的这 100 行里做；空值（停牌等）不参与排序，始终沉底
  const moverRows = useMemo(() => {
    const rows = movers?.items ?? []
    if (!moverSort) return rows
    const { key, order } = moverSort
    const dir = order === 'ascend' ? 1 : -1
    return [...rows].sort((a, b) => {
      const av = a[key]
      const bv = b[key]
      const aNum = typeof av === 'number' && Number.isFinite(av)
      const bNum = typeof bv === 'number' && Number.isFinite(bv)
      if (!aNum && !bNum) return 0
      if (!aNum) return 1
      if (!bNum) return -1
      return ((av as number) - (bv as number)) * dir
    })
  }, [movers, moverSort])

  const changeMoverSort: TableProps<ScreenerMoverItem>['onChange'] = (_pagination, _filters, sorter) => {
    const single = Array.isArray(sorter) ? sorter[0] : sorter
    if (!single || !single.order) {
      setMoverSort(null)
      return
    }
    const key = String(single.columnKey ?? single.field ?? '')
    if (!key) {
      setMoverSort(null)
      return
    }
    setMoverSort({ key: key as MoverSortKey, order: single.order === 'ascend' ? 'ascend' : 'descend' })
  }

  const visibleItems = mode === 'agent' ? items : poolItems
  const tableColumns = columns
  // 智能体这条：总数来自服务器；自己筛这条：就是筛出来的那些
  const total = mode === 'agent' ? totalCount : visibleItems.length
  // 手机上「已显示」就是已加载多少；桌面每页就是服务器刚给的那一页
  const shown = items.length
  const canLoadMore = mode === 'agent' && items.length < totalCount

  const moreRef = useRef<HTMLDivElement | null>(null)

  /** 手机上滚到「加载更多」就自动去服务器取下一批。 */
  useEffect(() => {
    if (!isPhone || !canLoadMore || paging) return
    const node = moreRef.current
    if (!node) return
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          void fetchCandidates(pageSize, loadedRef.current, false)
        }
      },
      { rootMargin: '160px' },
    )
    observer.observe(node)
    return () => observer.disconnect()
  }, [isPhone, canLoadMore, paging, pageSize, fetchCandidates])

  if (loading) return <Skeleton active paragraph={{ rows: 10 }} />

  return (
    <div>
      <OfficialIndexCard />
      <div className="discover-bar">
        <div className="discover-search">
          <Input.Search
            value={keyword}
            onChange={(event) => setKeyword(event.target.value)}
            onSearch={(value) => void runSearch(value)}
            placeholder="搜一只：代码或名称"
            loading={searching}
            allowClear
          />
        </div>
        <div className="discover-tools">
          <Segmented
            size="small"
            value={mode}
            onChange={(value) => {
              const next = value as Mode
              setMode(next)
              // 第一次进自己筛：给一组两边市场通用的默认条件
              if (next === 'filter' && !conditions.length) setConditions(DEFAULT_CONDITIONS)
            }}
            options={[
              { label: '按口径排名', value: 'agent' },
              { label: '自定义筛选', value: 'filter' },
              { label: '市场榜单', value: 'movers' },
              { label: '每日筛选', value: 'daily' },
            ]}
          />
          {mode !== 'movers' && mode !== 'daily' ? (
            <Segmented
              size="small"
              value={view}
              onChange={(value) => changeView(value as View)}
              options={[
                { label: '卡片', value: 'card' },
                { label: '列表', value: 'list' },
              ]}
            />
          ) : null}
        </div>
      </div>
      {hits.length ? (
        <div className="pick-list discover-hits">
          {hits.map((hit) => {
            const key = hit.market + ':' + hit.code
            return (
              <div className="pick-row" key={key}>
                <strong>{hit.name}</strong>
                <span>
                  {hit.code}
                  {hit.market === 'HK' ? ' · 港股' : ''}
                  {hit.industry ? ' · ' + hit.industry : ''}
                  {hit.reit_type ? ' · ' + hit.reit_type : ''}
                </span>
                <button type="button" className="my-act primary" onClick={() => void openByCode(hit.market, hit.code, hit.industry)}>看个股</button>
                <button type="button" className="my-act" disabled={addBusy === key || added[key]} onClick={() => void addHit(hit)}>
                  {added[key] ? '已加' : '加自选'}
                </button>
              </div>
            )
          })}
        </div>
      ) : null}
      {mode === 'filter' ? (
        <div className="filter-board">
          <div className="filter-row">
            <Segmented
              size="small"
              value={market}
              onChange={(value) => switchMarket(value as 'A' | 'HK')}
              options={[
                { label: 'A 股', value: 'A' },
                { label: '港股', value: 'HK' },
              ]}
            />
            <Select
              size="small"
              style={{ width: 196 }}
              value={industry || undefined}
              onChange={(value) => {
                const next = value || ''
                setIndustry(next)
                void loadIndustry(next)
              }}
              options={industries.map((row) => ({ label: row.level1 + ' · ' + row.count + ' 只', value: row.level1 }))}
              placeholder="看一个行业的成分股"
              allowClear
              showSearch
              optionFilterProp="label"
            />
            <span className="discover-label">我的预设</span>
            <div className="discover-chips">
              {presets.map((preset) => (
                <button type="button" key={preset.id} className="discover-chip" onClick={() => applyPreset(preset)}>
                  {preset.name}
                  <span
                    className="discover-chip-x"
                    role="button"
                    aria-label={'删掉预设 ' + preset.name}
                    onClick={(event) => {
                      event.stopPropagation()
                      void removePreset(preset)
                    }}
                  >
                    ×
                  </span>
                </button>
              ))}
              <button
                type="button"
                className="discover-chip add"
                onClick={() => {
                  setPresetName('')
                  setPresetOpen(true)
                }}
              >
                + 存当前条件
              </button>
            </div>
          </div>
          {researchPresets.length ? (
            <div className="filter-row research-presets">
              <span className="discover-label">研究口径</span>
              <div className="discover-chips">
                {researchPresets.map((preset) => (
                  <button
                    type="button"
                    key={preset.key}
                    className={'discover-chip' + (activeResearchPreset === preset.key ? ' on' : '')}
                    title={preset.desc}
                    onClick={() => applyResearchPreset(preset)}
                  >
                    {preset.name}
                  </button>
                ))}
                <span className="discover-label">点一下载入条件，可继续改；要保留点「+ 存当前条件」</span>
              </div>
            </div>
          ) : null}
          {activeResearchPreset ? (
            <div className="discover-preset-desc">
              {researchPresets.find((preset) => preset.key === activeResearchPreset)?.desc}
            </div>
          ) : null}
          {industry ? (
            <div className="discover-industry">
              <div className="discover-industry-head">
                <span>
                  <b>{industry}</b>
                  {industryData ? ' · ' + industryData.members + ' 只' : ''}
                </span>
                {industryLoading ? <span>取数中…</span> : null}
              </div>
              {industryData && industryData.status === 'empty' ? (
                <span className="discover-label">这个行业还没有归好类的成分股</span>
              ) : null}
              {industryData && industryData.status === 'ready' ? (
                <div className="discover-industry-list">
                  {industryData.rows.map((row) => {
                    const code = String(row.code ?? '')
                    const key = market + ':' + code
                    const name = String(row.name ?? code)
                    return (
                      <div className="discover-stock" key={key}>
                        <div className="discover-stock-main">
                          <strong>{name}</strong>
                          <span>{industryRowFacts(row, industryData.columns)}</span>
                        </div>
                        <div className="discover-stock-acts">
                          <button type="button" className="my-act primary" onClick={() => void openByCode(market, code, industry)}>看个股</button>
                          <button type="button" className="my-act" disabled={addBusy === key || added[key]} onClick={() => void addByCode(market, code, industry)}>
                            {added[key] ? '已加' : '加自选'}
                          </button>
                        </div>
                      </div>
                    )
                  })}
                </div>
              ) : null}
            </div>
          ) : null}
          <PoolFilter
            metrics={metrics}
            conditions={conditions}
            minHits={minHits}
            sortKey={metrics.some((metric) => metric.key === sortKey) ? sortKey : defaultSort}
            sortDescending={sortDescending}
            onConditionsChange={(next) => {
              setConditions(next)
              setActiveResearchPreset('')
            }}
            onMinHitsChange={setMinHits}
            onSortChange={(nextKey, nextDescending) => {
              setSortKey(nextKey)
              setSortDescending(nextDescending)
              setActiveResearchPreset('')
            }}
            onUseCriteria={useMyCriteria}
            onClear={() => {
              setConditions([])
              setActiveResearchPreset('')
            }}
            steps={poolSteps}
            loading={poolLoading && !poolBusy}
          />
          {poolBusy ? <div className="sentinel-scanning">正在拉全市场数据…</div> : null}
          {poolError ? <div className="sentinel-error">{poolError}</div> : null}
        </div>
      ) : null}
      {mode === 'movers' ? (
        <>
          <div className="filter-board movers-board">
            <div className="filter-row">
              <Segmented
                size="small"
                value={market}
                onChange={(value) => setMarket(value as 'A' | 'HK')}
                options={[
                  { label: 'A 股', value: 'A' },
                  { label: '港股', value: 'HK' },
                ]}
              />
              <div className="discover-chips">
                {MOVER_LISTS.map((option) => (
                  <button
                    type="button"
                    key={option.value}
                    className={'discover-chip' + (moverList === option.value ? ' on' : '')}
                    onClick={() => setMoverList(option.value)}
                  >
                    {option.label}
                  </button>
                ))}
              </div>
            </div>
            <div className="movers-meta">
              <span>
                数据截至 {movers?.generated_at ? dateTime(movers.generated_at) : '—'} · {market === 'A' ? 'A 股' : '港股'}
              </span>
              <Button
                size="small"
                icon={<ReloadOutlined />}
                loading={moverRefreshing}
                disabled={moverLoading}
                onClick={() => void loadMovers(true)}
              >
                刷新
              </Button>
            </div>
          </div>
          {moverError ? (
            <div className="sentinel-error movers-error">
              <span>{moverError}</span>
              <button type="button" className="my-act" onClick={() => void loadMovers(Boolean(movers))}>
                重试
              </button>
            </div>
          ) : null}
          {moverLoading || moverStage ? (
            <div className="sentinel-scanning">
              {moverStage ? `正在拉数据…（阶段：${moverStage}）` : '正在拉数据…'}
            </div>
          ) : null}
          {moverRows.length ? (
            <Table<ScreenerMoverItem>
              className="sentinel-table movers-table"
              size="small"
              columns={moverColumns}
              dataSource={moverRows}
              rowKey={(item) => `${item.market}:${item.code}`}
              pagination={false}
              scroll={{ x: 900 }}
              onChange={changeMoverSort}
              onRow={(item) => ({
                onClick: () => void openByCode(item.market, item.code, item.industry ?? ''),
                style: { cursor: 'pointer' },
              })}
            />
          ) : !moverLoading && !moverError && movers ? (
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="这个榜单暂时没有数据" />
          ) : null}
        </>
      ) : null}
      {mode === 'daily' ? (
        <>
          <div className="filter-board daily-board">
            <div className="filter-row">
              <Segmented
                size="small"
                value={market}
                onChange={(value) => {
                  setMarket(value as 'A' | 'HK')
                  setDailyExpanded(false)
                }}
                options={[
                  { label: 'A 股', value: 'A' },
                  { label: '港股', value: 'HK' },
                ]}
              />
              <div className="discover-chips">
                {DAILY_RULES.map((rule) => (
                  <button
                    type="button"
                    key={rule.key}
                    className={'discover-chip' + (dailyRule === rule.key ? ' on' : '')}
                    onClick={() => {
                      setDailyRule(rule.key)
                      setDailyExpanded(false)
                    }}
                  >
                    {rule.label}
                  </button>
                ))}
              </div>
            </div>
            <div className="daily-meta">
              <span>
                {daily?.scan_date
                  ? `扫描日 ${daily.scan_date} · 共 ${daily.total} 只 · 运行于 ${dateTime(daily.run_at)}`
                  : daily
                    ? '还没有运行结果（每天 18:15 自动跑）'
                    : '正在读取…'}
              </span>
              <Button
                size="small"
                icon={<ReloadOutlined />}
                loading={dailyLoading}
                onClick={() => void fetchDaily(dailyRule, market, dailyExpanded)}
              >
                刷新
              </Button>
            </div>
          </div>
          {daily?.notes?.length ? (
            <div className="daily-notes">
              {daily.notes.map((note) => (
                <div key={note}>{note}</div>
              ))}
            </div>
          ) : null}
          {daily?.run_detail ? <div className="daily-run">本次运行：{daily.run_detail}</div> : null}
          {dailyError ? (
            <div className="sentinel-error movers-error">
              <span>{dailyError}</span>
              <button
                type="button"
                className="my-act"
                onClick={() => void fetchDaily(dailyRule, market, dailyExpanded)}
              >
                重试
              </button>
            </div>
          ) : null}
          {dailyLoading && !daily ? <Skeleton active paragraph={{ rows: 5 }} /> : null}
          {daily && !daily.available ? (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description={`${daily.rule_label}暂不覆盖${daily.market_label}`}
            />
          ) : daily && daily.items.length ? (
            <>
              <Table<DailyScreenItem>
                className="sentinel-table daily-table"
                size="small"
                columns={dailyColumns}
                dataSource={daily.items}
                loading={dailyLoading}
                rowKey={(item) => `${item.market}:${item.code}`}
                pagination={false}
                scroll={{ x: 680 }}
                onRow={(item) => ({
                  onClick: () => void openByCode(item.market, item.code, item.industry ?? ''),
                  style: { cursor: 'pointer' },
                })}
              />
              <div className="daily-more">
                <span className="sentinel-more-range">
                  已显示 {daily.items.length} / 共 {daily.total} 只
                </span>
                {daily.total > 20 ? (
                  <Button
                    size="small"
                    loading={dailyLoading}
                    onClick={() => setDailyExpanded((prev) => !prev)}
                  >
                    {dailyExpanded ? '收起只看前 20' : `展开全部（共 ${daily.total} 只）`}
                  </Button>
                ) : null}
              </div>
            </>
          ) : daily && !dailyLoading ? (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description={
                daily.scan_date ? '这条规则今天没有命中的票' : '还没有运行结果（每天 18:15 自动跑）'
              }
            />
          ) : null}
        </>
      ) : null}
      {mode === 'agent' || mode === 'filter' ? (
        <>
          {mode === 'agent' && scanning ? <div className="sentinel-scanning">正在重新扫描…</div> : null}
          {mode === 'agent' && scanError ? <div className="sentinel-error">扫描失败：{scanError}</div> : null}
          {pagingError ? <div className="sentinel-error">这一页没取到：{pagingError}</div> : null}
          {visibleItems.length ? (
        view === 'list' ? (
          <Table<SentinelCandidateItem>
            className="sentinel-table"
            size="small"
            columns={tableColumns}
            dataSource={visibleItems}
            loading={paging}
            scroll={{ x: 640 }}
            rowKey={(item) => `${item.market}:${item.code}`}
            pagination={
              isPhone || mode !== 'agent'
                ? false
                : {
                    current: page,
                    pageSize,
                    total,
                    disabled: paging,
                    showSizeChanger: false,
                    size: 'small',
                    position: ['bottomCenter'],
                    showTotal: (count: number) => `共 ${count} 只`,
                    onChange: (next: number) => {
                      setPage(next)
                      void fetchCandidates(pageSize, (next - 1) * pageSize, true)
                    },
                  }
            }
            onRow={(item) => ({
              onClick: () => void open(item),
              style: { cursor: 'pointer' },
            })}
          />
        ) : (
        // 翻页时给一层真遮罩：卡片没有表格那种自带进度，不给反馈就像点了没反应
        <Spin spinning={paging}>
        <div className="sentinel-grid">
          {visibleItems.map((item) => {
            const key = item.market + ':' + item.code
            const badge = cardBadge(item, mode, hasModel)
            return (
              <div
                role="button"
                tabIndex={0}
                key={key}
                className={`sentinel-card${opening === key ? ' loading' : ''}`}
                onClick={() => void open(item)}
                onKeyDown={(event) => {
                  if (event.key !== 'Enter' && event.key !== ' ') return
                  event.preventDefault()
                  void open(item)
                }}
              >
                <div className="sentinel-card-head">
                  <div className="sentinel-name">
                    <strong>{item.name}</strong>
                    {/* 港股不一定有行业，空的就别留一个孤零零的分隔符 */}
                    <span>{item.industry ? `${item.code} · ${item.industry}` : item.code}</span>
                  </div>
                  <div className="sentinel-head-right">
                    <span className="sentinel-mcap">
                      {MARKET_CAP.label + ' ' + formatMetric(item.snapshot.market_cap, MARKET_CAP)}
                    </span>
                    <span className="sentinel-score" title={badge.title}>{badge.text}</span>
                  </div>
                </div>
                <div className="sentinel-hits" title={item.hits.map((hit) => labels[hit] ?? hit).join(' · ')}>
                  {item.hits.map((hit) => <span key={hit}>{labels[hit] ?? hit}</span>)}
                </div>
                {hasModel && item.brief ? <div className="sentinel-brief">{item.brief}</div> : null}
                <dl className="sentinel-metrics">
                  {METRICS.map((metric) => (
                    <div key={metric.key}>
                      <dt>{metric.label}</dt>
                      <dd>{formatMetric(item.snapshot[metric.key], metric)}</dd>
                    </div>
                  ))}
                </dl>
                {/* 卡片本身可点：动作区要把点击和回车都截住，不然会顺手打开个股页 */}
                <div
                  className="sentinel-actions"
                  onClick={(event) => event.stopPropagation()}
                  onKeyDown={(event) => event.stopPropagation()}
                >
                  <button
                    type="button"
                    className="sentinel-act primary"
                    disabled={busy === key}
                    onClick={() => void research(item)}
                  >
                    深入研究
                  </button>
                  <button
                    type="button"
                    className="sentinel-act"
                    disabled={addBusy === key || added[key]}
                    onClick={() => void addByCode(item.market, item.code, item.industry)}
                  >
                    {added[key] ? '已加自选' : '加自选'}
                  </button>
                  <button
                    type="button"
                    className="sentinel-act ghost"
                    disabled={busy === key}
                    onClick={() => setCorrecting(item)}
                  >
                    不对
                  </button>
                </div>
              </div>
            )
          })}
        </div>
        </Spin>
        )
      ) : mode === 'filter' && (poolLoading || poolBusy) ? null : (
        <Empty
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description={
            mode === 'filter'
              ? '没筛出符合条件的票'
              : owner
                ? '今天还没有扫描结果'
                : '今天还没有扫描结果（由主人运行扫描）'
          }
        >
          {mode === 'agent' && owner ? (
            <Button
              type="primary"
              loading={scanStarting}
              disabled={scanning}
              onClick={() => void startScan()}
            >
              {scanning ? '正在扫描…' : '扫描一次'}
            </Button>
          ) : null}
        </Empty>
      )}
      {/* 手机上滚到底自动续，同时留个按钮兜底；桌面上卡片视图用翻页器（列表的分页在表格里） */}
      {isPhone && mode === 'agent' && (shown > 0 || canLoadMore) ? (
        <div className="sentinel-more" ref={moreRef}>
          {/* 范围提示：不用点也知道自己在哪、还剩多少 */}
          <span className="sentinel-more-range">
            {canLoadMore ? `${shown} / ${total}` : `共 ${total} 只，到底了`}
          </span>
          {canLoadMore ? (
            <Button
              size="small"
              loading={paging}
              onClick={() => void fetchCandidates(pageSize, loadedRef.current, false)}
            >
              加载更多
            </Button>
          ) : null}
        </div>
      ) : null}
      {!isPhone && mode === 'agent' && view === 'card' && total > pageSize ? (
        <Pagination
          className="sentinel-page"
          size="small"
          current={page}
          pageSize={pageSize}
          total={total}
          showSizeChanger={false}
          showTotal={(count: number) => `共 ${count} 只`}
          disabled={paging}
          onChange={(next: number) => {
            setPage(next)
            void fetchCandidates(pageSize, (next - 1) * pageSize, true)
          }}
        />
      ) : null}
        </>
      ) : null}
      <Modal
        open={presetOpen}
        title="存下这套条件"
        onCancel={() => setPresetOpen(false)}
        onOk={() => void savePreset()}
        okText="存下来"
        cancelText="取消"
        confirmLoading={presetSaving}
        destroyOnHidden
      >
        <Input
          value={presetName}
          onChange={(event) => setPresetName(event.target.value)}
          onPressEnter={() => void savePreset()}
          maxLength={40}
          placeholder="例如：低估值高股息"
        />
      </Modal>
      <CorrectionModal
        open={correcting !== null}
        title={correcting ? '哪里不对 · ' + correcting.name : ''}
        onClose={() => setCorrecting(null)}
        onSubmit={async (reason, text) => {
          if (correcting) await correct(correcting, reason, text)
        }}
      />
    </div>
  )
}
