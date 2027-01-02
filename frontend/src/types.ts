export type Priority = 'high' | 'medium' | 'low' | 'insufficient_data'
export type AlertLevel = 'critical' | 'important' | 'routine'

export interface Security {
  id: number
  market: 'A' | 'HK'
  code: string
  symbol: string
  name: string
  industry: string
  /** REIT 的文字类型提示（仅展示，不参与任何算法）；非 REIT 为空串。 */
  reit_type?: string
  sector_template: string
}

export interface ReportSummary {
  version: number
  one_line_view: string
  research_priority: Priority
  data_as_of: string
  catalyst_count: number
  risk_count: number
}

export interface ThesisSummary {
  open: number
  confirmed: number
  broken: number
  expired: number
  needs_review: number
  total: number
  hit_rate: number | null
  next_due_at: string | null
}

export interface CheckpointItem {
  id: number
  kind: 'target' | 'invalidation' | 'regression' | 'catalyst' | 'signpost' | 'verification'
  kind_label: string
  text: string
  detail: string
  status: 'open' | 'confirmed' | 'broken' | 'expired' | 'dropped' | 'superseded'
  version: number
  check_type: string
  check_value: number | null
  due_at: string | null
  needs_review: boolean
  evidence_note: string
  resolve_note: string
  /** 最近一次 AI 核对的结论；null = 从没问过模型 */
  ai_verdict: 'confirmed' | 'broken' | 'insufficient' | null
  created_at: string
  resolved_at: string | null
}

export interface ReportDiffRow {
  field: string
  label: string
  before: string
  after: string
  changed: boolean
}

export interface ThesisData {
  security: Security
  summary: ThesisSummary | null
  checkpoints: CheckpointItem[]
  version: number | null
  previous_version: number | null
  diff: ReportDiffRow[] | null
}

export interface BriefData {
  security: { id: number; code: string; name: string; market: string; industry: string }
  as_of: string
  last_price: number | null
  market_cap: number | null
  pe_ttm: number | null
  pb: number | null
  return_1y_pct: number | null
  distance_from_52w_high_pct: number | null
  /** 库里算好的估值指标：三年的 PE/PB 分位和 ROE，不靠研报也不调模型。 */
  pe_percentile_3y: number | null
  pb_percentile_3y: number | null
  roe_now: number | null
  roe_trend_3y: number | null
  documents: number
  latest_document: string
  warning: string
}

export interface SecurityRef {
  id: number
  code: string
  name: string
  market: string
  industry: string
}

/** 周期表现：十个区间涨幅（%），取不到为 null。 */
export interface ReturnsData {
  security: SecurityRef
  as_of: string
  items: { key: string; label: string; pct: number | null }[]
  warning: string
}

export interface StatCell {
  key: string
  label: string
  value: number | null
  format: 'num' | 'num2' | 'pct' | 'signed_pct' | 'money'
}

export interface StatsData {
  security: SecurityRef
  as_of: string
  report_date: string
  report_period: string
  currency: string
  groups: { title: string; cells: StatCell[] }[]
  warning: string
}

export interface FinancialRow {
  report_date: string
  period: string
  revenue: number | null
  revenue_yoy_pct: number | null
  net_profit_parent: number | null
  net_profit_parent_yoy_pct: number | null
  gross_margin_pct: number | null
  net_margin_pct: number | null
  eps: number | null
  bps: number | null
  roe_pct: number | null
  roic_pct: number | null
  ocf_per_share: number | null
  debt_asset_ratio_pct: number | null
  current_ratio: number | null
}

export type FinValueKind = 'money' | 'pct' | 'num2' | 'num1'

export interface FinIndicatorRow {
  key: string
  label: string
  kind: FinValueKind
  values: (number | null)[]
  yoy?: (number | null)[] | null
}

export interface FinIndicatorGroup {
  title: string
  rows: FinIndicatorRow[]
}

export interface FinStatementRow {
  label: string
  kind: 'money' | 'num2'
  section: boolean
  values: (number | null)[]
}

export interface FinView {
  metrics: FinancialRow[]
  indicator_groups: FinIndicatorGroup[]
  statements: {
    income: FinStatementRow[]
    balance: FinStatementRow[]
    cash: FinStatementRow[]
  }
}

export interface FinancialDetail {
  source: string
  warning: string
  annual: FinView | null
  report: FinView | null
}

export interface FinancialsData {
  security: SecurityRef
  source: string
  currency: string
  report_date: string
  report_period: string
  annual: FinancialRow[]
  latest: FinancialRow | null
  detail?: FinancialDetail | null
  warning: string
}

export interface PeerRow {
  code: string
  name: string
  market: string
  price: number | null
  change_pct: number | null
  market_cap: number | null
  pe_ttm: number | null
  pb: number | null
  roe_pct: number | null
}

export interface PeersData {
  security: SecurityRef
  industry: string
  items: PeerRow[]
  warning: string
}

export interface SpaceInfo {
  status: 'ok' | 'no_report' | 'no_target' | 'no_price'
  price?: number
  target_low?: number
  target_high?: number
  target_mid?: number
  upside_pct?: number
}

export interface WatchlistQuote {
  price: number | null
  /** 昨收与涨跌幅（交易页自选列表用；行情取不到为 null）。 */
  prev_close?: number | null
  change_pct?: number | null
  pe_now: number | null
  pb_now: number | null
  roe_now: number | null
  pe_percentile_3y: number | null
  pb_percentile_3y: number | null
  roe_trend_3y: number | null
  as_of: string
  /** 行情时间（来自统一行情快照）；逐只补价兜底时为空。 */
  quote_as_of?: string
}

export interface WatchlistItem {
  id: number
  security: Security
  thesis_note: string
  added_at: string
  last_checked_at: string | null
  thesis: ThesisSummary | null
  report: ReportSummary | null
  space: SpaceInfo | null
  /** 现价 + 估值分位：GET /api/watchlist 带上，dashboard 里没有。 */
  quote?: WatchlistQuote | null
}

export interface AlertItem {
  id: number
  security_id: number
  security_name: string
  security_symbol: string
  /** 为空是估值信号或判断点提醒，有值是公告告警：今天页靠 kind 分开。 */
  document_id: number | null
  /** 公告原文链接；估值信号 / 判断点提醒或没有关联公告时为空串。 */
  source_url: string
  kind: 'valuation' | 'notice' | 'checkpoint' | 'research'
  level: AlertLevel
  title: string
  body: string
  sent: boolean
  created_at: string
  /** 用户手动标了「已处理」，就不再算未处理告警。 */
  handled: boolean
  handled_at: string | null
}

export interface NoticeSecurityOption {
  security_id: number
  security_name: string
  security_symbol: string
  notice_count: number
}

export interface NoticesData {
  items: AlertItem[]
  total: number
  important_total: number
  security_count: number
  page: number
  page_size: number
  securities: NoticeSecurityOption[]
}

export type TriggerStatus = 'active' | 'paused' | 'triggered'
export type TriggerDirection = 'at_or_below' | 'at_or_above'

export interface TriggerItem {
  id: number
  security_id: number
  security_name: string
  security_symbol: string
  direction: TriggerDirection
  target_price: number
  /** 设提醒时的基准价，仅作行情取不到时的兜底 */
  base_price: number | null
  /** 当前现价（接口按最新行情现算，取不到时回落 base_price） */
  current_price: number | null
  /** 现价距离触发价百分比（负=还需下跌，正=还需上涨） */
  distance_pct: number | null
  status: TriggerStatus
  note: string
  /** 一句话说清为什么提醒你（后端从备注解析 / 拼出来的人话） */
  why: string
  /** 研报依据（到价研报提醒的长推导，待办卡折叠显示） */
  note_basis: string
  /** 研报失效条件（同样折叠显示） */
  note_invalidation: string
  source: string
  created_at: string
  last_checked_at: string | null
  triggered_at: string | null
}

export interface TriggerEventItem {
  id: number
  trigger_id: number
  security_id: number
  security_name: string
  security_symbol: string
  observed_price: number
  target_price: number
  direction: TriggerDirection
  title: string
  body: string
  /** 一句话说清为什么提醒你（与触发器同源） */
  why: string
  /** 研报依据（折叠显示） */
  note_basis: string
  /** 研报失效条件（折叠显示） */
  note_invalidation: string
  sent: boolean
  /** 用户手动标了「已处理」，就从今天页待办里收起来。 */
  handled: boolean
  handled_at: string | null
  created_at: string
}

export interface CandidateItem {
  id: number
  scan_date: string
  market: 'A' | 'HK'
  code: string
  symbol: string
  name: string
  rank: number | null
  score: number
  reasons: string[]
  snapshot: {
    price?: number
    amount?: number
    market_cap?: number
    pe_ttm?: number
    pb?: number
    return_60d_pct?: number
    turnover_pct?: number
    industry?: string
  }
  status: 'shortlisted' | 'researching' | 'researched' | 'failed' | 'filtered_out'
  security_id: number | null
  last_error: string
}

export interface RoleLens {
  role: 'technical' | 'fundamental' | 'risk'
  view: string
  key_signals: string[]
  target_price_low: number | null
  target_price_high: number | null
  confidence: string
  objection: string
}

export interface RoleReview {
  technical: RoleLens
  fundamental: RoleLens
  risk: RoleLens
  cross_check: {
    agreements: string[]
    conflicts: string[]
    resolution: string
    target_price_adjustment: string
  }
}

export interface JobItem {
  id: number
  job_name: string
  status: 'running' | 'success' | 'failed'
  detail: string
  started_at: string
  finished_at: string | null
}

/** 最近一次数据库备份（GET /api/backup）。 */
export interface BackupInfo {
  file: string
  size: number
  created_at: string
  count: number
}

export interface DataSourceItem {
  source: string
  label: string
  group: string
  role: string
  ok: boolean
  latency_ms: number
  detail: string
  checked_at: string | null
}

export interface DataSourceHealth {
  status: 'ok' | 'degraded' | 'down' | 'stale' | 'unknown'
  healthy: boolean
  checked_at: string | null
  age_minutes: number | null
  sources: DataSourceItem[]
  down_groups: string[]
  failed?: string[]
  message: string
}

/** 当前计划：智能体按记忆与工作台事实维护的观察 / 研究 / 待确认下一步。 */
export interface PlanItem {
  id: number
  security_id: number | null
  security_name: string
  security_symbol: string
  title: string
  detail: string
  reason: string
  status: string
  created_at: string
  updated_at: string
}

/** 阻碍：authorization 缺授权 / operation 操作意见（需确认，不自动下单）/ info 缺资料。 */
export interface BlockerItem {
  id: number
  plan_id: number | null
  security_id: number | null
  security_name: string
  security_symbol: string
  kind: 'authorization' | 'operation' | 'info' | string
  kind_label: string
  source: string
  title: string
  detail: string
  action_hint: string
  status: string
  created_at: string
  updated_at: string
  resolved_at: string | null
}

/** 今日推荐信息流的一条：模型从确定性候选池里挑出并写明为什么推给你。 */
export interface TodayFeedItem {
  id: number
  date: string
  kind: string
  kind_label: string
  security_id: number | null
  security_name: string
  security_symbol: string
  ref_type: string
  ref_id: number | null
  title: string
  why: string
  priority: number
  payload: Record<string, unknown>
  status: string
  created_at: string
  updated_at: string
  handled_at: string | null
}

/** 待办页的一次表态记录：知道了 / 不用了，带可选原因与原话。 */
export interface TodoFeedbackResult {
  id: number
  target_type: 'today_item' | 'blocker' | 'alert' | 'trigger_event' | string
  target_id: number
  target_kind: string
  action: 'handled' | 'dismissed' | string
  reason: string
  reason_label: string
  text: string
  source: string
  active: boolean
  note_id: number | null
  security_id: number | null
  market: string
  code: string
  name: string
  snapshot: Record<string, unknown>
  created_at: string
  updated_at: string
}

export interface PlansRefreshResult {
  updated: boolean
  skipped: string
  change_summary?: string
  stats?: {
    plans_created?: number
    plans_updated?: number
    plans_dropped?: number
    blockers_open?: number
  }
  plans: PlanItem[]
  blockers: BlockerItem[]
}

export interface TodayFeedRefreshResult {
  updated: boolean
  skipped: string
  selected?: number
  items: TodayFeedItem[]
}

export interface DashboardData {
  /** 自选股"明显低估"的门槛：现价低于目标价区间中值多少个百分点算机会 */
  undervalued_threshold_pct: number
  status: {
    ark_configured: boolean
    feishu_configured: boolean
    scheduler_enabled: boolean
  }
  metrics: {
    watchlist_count: number
    report_count: number
    critical_alert_count: number
    pending_research_count: number
    active_trigger_count: number
    trigger_event_count: number
    pending_notification_count: number
    candidate_count: number
    plan_count: number
    blocker_count: number
    today_item_count: number
  }
  watchlist: WatchlistItem[]
  alerts: AlertItem[]
  jobs: JobItem[]
  triggers: TriggerItem[]
  trigger_events: TriggerEventItem[]
  plans: PlanItem[]
  blockers: BlockerItem[]
  today_items: TodayFeedItem[]
  today_date: string
  daily_screen?: DailyScreenOverview
  research_projects?: ResearchProject[]
}

export interface FeishuIntegrationStatus {
  connected: boolean
  mode: 'app' | 'webhook' | 'none'
  app_id: string
  recipient_ready: boolean
  tenant_brand: string
  connected_at: string | null
}

export interface FeishuConnectSession {
  session_id: string
  status: 'starting' | 'waiting_scan' | 'connected' | 'expired' | 'failed'
  qr_url: string
  expires_at: string | null
  error: string
  app_id: string
}

/** 一条模型服务档案的公开视图（不含密钥明文）。 */
export interface LlmProfileView {
  id: string
  name: string
  enabled: boolean
  connected: boolean
  source: string
  is_default: boolean
  config: { base_url: string; model: string }
  secrets: { api_key: boolean }
  updated_at: string
}

/** 新建 / 更新模型档案时提交的字段；api_key 留空表示保留原值。 */
export interface LlmProfilePayload {
  name?: string
  base_url?: string
  model?: string
  api_key?: string
  enabled?: boolean
}

/** 连接中心：一个外部连接（通知渠道 / 模型服务 / 数据源）的当前状态；不回传密钥明文。 */
export interface ConnectionItem {
  kind: string
  category: 'notification' | 'model' | 'datasource' | string
  label: string
  description: string
  testable: boolean
  scannable: boolean
  connected: boolean
  /** app=飞书扫码应用 / webhook=飞书群机器人 / connection=连接中心 / env=环境变量 / kb=密钥库 / none */
  source: string
  detail: string
  config: Record<string, string>
  /** 每个密钥字段是否已保存（布尔，不含值） */
  secrets: Record<string, boolean>
  /** 模型服务专用：多条模型档案 + 环境变量兜底；其他连接没有这三个字段 */
  profiles?: LlmProfileView[]
  env_profile?: LlmProfileView
  default_profile_id?: string
}

export interface ConnectionsData {
  items: ConnectionItem[]
}

export interface Evidence {
  source_type: string
  source_title: string
  source_url?: string
  page?: number
  statement: string
}

export interface ResearchPoint {
  title: string
  analysis: string
  confidence: string
  evidence: Evidence[]
}

export interface Metric {
  name: string
  current_value: string
  prior_value?: string
  trend: string
  interpretation: string
  evidence: Evidence[]
}

export interface Catalyst {
  title: string
  category: string
  time_window: string
  impact_path: string
  priced_in: string
  confirmation_signals: string[]
  invalidation_conditions: string[]
  confidence: string
  evidence: Evidence[]
}

export interface ValuationRegression {
  mechanism: 'earnings_growth' | 'multiple_recovery' | 'both' | 'unresolved'
  current_anchor: string
  target_anchor: string
  path: string
  time_window: string
  milestones: string[]
  invalidation_conditions: string[]
}

export interface Scenario {
  name: 'bull' | 'base' | 'bear'
  thesis: string
  assumptions: string[]
  signposts: string[]
}

export interface ResearchReport {
  company: string
  security_code: string
  market: string
  industry: string
  sector_template: string
  data_as_of: string
  one_line_view: string
  research_priority: Priority
  business_model: string
  financial_metrics: Metric[]
  strengths: ResearchPoint[]
  risks: ResearchPoint[]
  governance_and_accounting: ResearchPoint[]
  valuation_view: string
  target_price_status: 'resolved' | 'unresolved'
  target_price_low: number | null
  target_price_high: number | null
  target_price_basis: string
  invalidation_condition: string
  valid_until: string
  valuation_regression: ValuationRegression | null
  undervaluation_hypotheses: ResearchPoint[]
  value_trap_risks: ResearchPoint[]
  catalysts: Catalyst[]
  scenarios: Scenario[]
  verification_checklist: string[]
  missing_information: string[]
  disclaimer: string
  role_review: RoleReview | null
}

export interface DocumentItem {
  id: number
  doc_type: string
  title: string
  published_at: string
  source_name: string
  source_url: string
  parsed: boolean
}

export interface SecurityDetailData {
  security: Security
  analysis: null | { id: number; version: number; model: string; created_at: string }
  report: ResearchReport | null
  documents: DocumentItem[]
  histories: Array<{ id: number; version: number; model: string; data_as_of: string; created_at: string }>
  changes: Array<{ id: number; data_as_of: string; created_at: string; payload: Record<string, unknown> }>
  alerts: AlertItem[]
  /** 这只票在不在自选里；在的话带关注理由，详情页据此给「移出自选 / 改理由」。 */
  watchlist: { id: number; thesis_note: string; added_at: string } | null
  triggers: TriggerItem[]
  trigger_events: TriggerEventItem[]
  /** 最新研报对照当前框架：无研报为 null；只读、不升版。 */
  framework_check: FrameworkCheck | null
}

/** 单只股票的研究任务状态，由后端 research_status 表读出。 */

export interface ResearchStatus {
  status: 'idle' | 'running' | 'cancelling' | 'cancelled' | 'success' | 'failed' | 'interrupted' | 'stalled'
  running: boolean
  step: number
  total: number
  stage: string
  detail: string
  steps: string[]
  started_at: string | null
  updated_at: string | null
  elapsed_seconds: number
  silent_seconds: number
  stall_after_seconds: number
  stalled: boolean
  cancelling: boolean
}

/** 运行参数：请求超时、失败重试次数、研究材料上限。 */
export interface LlmRuntimeSettings {
  timeout_seconds: number
  max_retries: number
  research_context_chars: number
}

/** 按功能选模型：profile 为空串表示跟随研究模型；model 为空串表示沿用研究模型名。 */
export type ModelRoleConfig = Record<string, { profile: string; model: string }>

/** 运行时设置：研究用哪个模型。模型清单由网关给出，后端带缓存与兜底。 */
export interface SettingsData {
  research_model: string
  env_default_model: string
  models: string[]
  ark_configured: boolean
  /** 推理等级：空串表示不传参数，交给网关默认 */
  research_effort: string
  efforts: string[]
  /** 自选股"明显低估"的门槛：现价低于目标价区间中值多少个百分点算机会 */
  undervalued_threshold_pct: number
  /** 5 个功能角色（research / assistant / background / rule_draft / evaluation）的档案指定 */
  model_roles: ModelRoleConfig
  /** 「按功能选模型」可选的档案（只列启用且可用的，不含密钥） */
  profile_options: Array<{ id: string; name: string; model: string; is_default: boolean }>
  default_profile_id: string
  llm_runtime: LlmRuntimeSettings
}

/** 筛选指标目录里的一项：指标只能从这里选，AI 翻译出来的条件也一样。 */

export interface ClaimItem {
  id: number
  scope_type: 'security' | 'sector'
  scope_key: string
  security_id: number | null
  kind: 'thesis' | 'catalyst'
  kind_label: string
  slot: string
  statement: string
  basis: string
  mechanism: string
  anchors: Record<string, string>
  time_window: string
  invalidations: string[]
  milestones: string[]
  status: 'watch' | 'validating' | 'verified' | 'rejected' | 'void'
  status_label: string
  origin: 'model' | 'human'
  version: number
  history: { version: number; statement: string; basis: string; at: string }[]
  source_analysis_id: number | null
  checkpoint_id: number | null
  created_at: string
  updated_at: string
  security_name: string
  security_code: string
}

/** 我的口径里的一条标签：一句人话 + 背后挂的指标和阈值。 */
export interface CriterionItem {
  id: number
  tag_key: string
  dimension: string
  label: string
  metric: string
  op: string
  value: number
  enabled: boolean
}

/** 扫描状态：有没有在跑、后面还排着一个没有、上一次有没有出错。 */
export interface SentinelScanStatus {
  running: boolean
  pending: boolean
  error: string
}

/** 改完一条口径的返回：口径本身 + 后端有没有顺手把今天的推荐重扫一遍。 */
export interface CriterionUpdateResult extends CriterionItem {
  rescan: { started: boolean; queued: boolean }
}

/** 待办里的一条信号。body 是后端写好的事实清单，一行一条。 */
export interface PendingSignal {
  id: number
  security_id: number
  market: string
  code: string
  name: string
  symbol: string
  title: string
  body: string
  /** 一句话说清为什么提醒你；旧数据解析不出来时为空串 */
  why: string
  level: string
  sent: boolean
  created_at: string
}

/** 盯的盘子多大：待办空的时候用它说明「我在上班」。 */
export interface WatchingSummary {
  total: number
  holding: number
  watchlist: number
}

/** 候选落库时带的关键数字：卡片上「盯什么」就靠它。缺项表示当时没算出来。 */
export interface SentinelSnapshot {
  price?: number
  pe_ttm?: number
  pb?: number
  pe_percentile_3y?: number
  pb_percentile_3y?: number
  total_yield_pct?: number
  dividend_yield_pct?: number
  buyback_yield_pct?: number
  net_cash_to_cap_pct?: number
  roe?: number
  roe_trend_3y?: number
  debt_ratio?: number
  ocf_per_share?: number
  market_cap?: number
}

export interface SentinelCandidateItem {
  id: number
  scan_date: string
  market: string
  code: string
  name: string
  industry: string
  rank: number
  score: number
  total: number
  hits: string[]
  snapshot: SentinelSnapshot
  /** 像不像我买过的：0~100 分，和最像的那一只 */
  style_score: number
  style_match: string
  /** 卡片上那一句话：这只票为什么在名单里。没生成就没有这个字段 */
  brief?: string
  /** 我对这张卡表过态没有：深研，或者不感兴趣 + 理由 */
  feedback: SentinelFeedbackState | null
}

/** 我对一只候选的表态。理由只能是事实，看好看空不算。 */
export interface SentinelFeedbackState {
  action: 'dismiss' | 'research'
  reason: string
  reason_label: string
}

export interface SentinelFeedbackResult extends SentinelFeedbackState {
  market: string
  code: string
  name: string
  industry: string
  price: number | null
  scan_date: string
  updated_at: string
}

/** 回音的一侧：几只、涨跌各几只、后来平均涨跌。 */
export interface SentinelEchoSide {
  count: number
  priced: number
  up: number
  down: number
  flat: number
  avg_change_pct: number | null
  /** 中位数：一只翻倍的票带不偏它，复盘看的是「大多数怎样」。 */
  median_change_pct: number | null
  /** 这批票是从哪天的价算起的（推的那组是上一次扫描日）。 */
  entry_date: string
}

/** 被我否掉的那只：复盘页要写「名字 · 理由」。 */
export interface SentinelEchoDismissedItem {
  market: string
  code: string
  name: string
  reason_label: string
  change_pct: number | null
}

export interface SentinelEchoSummary {
  scan_date: string
  pushed: SentinelEchoSide & { researched: number }
  dismissed: SentinelEchoSide & { items: SentinelEchoDismissedItem[] }
}

/** 攒够次数的同类理由给的一条改口径建议：只建议，改不改由我。 */
export interface CriterionSuggestion {
  /** 统一建议的稳定 id（口径建议冷却 / 确认接口用） */
  id?: string
  tag_key: string
  criterion_id: number
  label: string
  current_value: number
  suggested_value: number
  reason: string
  reason_label: string
  count: number
  message: string
}

/** 一笔交易事实。只记事实，不含任何建议。 */
export interface TradeItem {
  id: number
  market: string
  code: string
  name: string
  side: 'buy' | 'add' | 'sell' | 'reduce' | 'hold' | 'note'
  trade_date: string
  price: number | null
  shares: number | null
  amount: number | null
  fee?: number | null
  reason: string
  source: string
  account?: 'real' | 'sim'
  reason_tag?: string
  horizon?: string
  invalidation?: string
  context?: Record<string, unknown> | null
}

/** 记忆里的一条规则：一句人话，写明阈值。 */
export interface PreferenceRule {
  tag_key: string
  label: string
  dimension: string
  text: string
  updated_at: string
}

/** 我说过的一句话：原话留着，停了也还留着。 */
export interface PreferenceNote {
  id: number
  market: string
  code: string
  name: string
  industry: string
  reason: string
  reason_label: string
  /** 这个理由实际会做什么：照实说，不吹「都生效」。 */
  effect: string
  text: string
  snapshot: Record<string, unknown>
  source: string
  active: boolean
  created_at: string
}

/** 纠正率：我否掉的次数占实际给我看过的卡数。 */
export interface PreferenceStats {
  days: number
  corrections: number
  cards_shown: number
  correction_rate: number | null
  cards_per_day: number
}

/** 我的风格画像：智能体现在按什么在挑（从交易和纠正里学出来的）。 */
export interface StyleProfile {
  summary: string[]
  sample_count: number
  negatives: number
}

/** 一条证据：一个市场、一个维度、一个来源，分不分得开「我买的」和「全市场」。 */
export interface EvidenceRow {
  dim: string
  label: string
  unit: string
  market: string
  source: string
  direction: string
  my_median: number | null
  market_median: number | null
  discrimination: number | null
  ci_low: number | null
  ci_high: number | null
  n_evidence: number
  last_seen: string
  /** 时间衰减的半衰期（天）；0 表示这一版没做衰减 */
  decay_half_life: number
  /** 我自己否掉的票有几只落在这个维度上（反例） */
  n_negative: number
  negative_discrimination: number | null
  negative_ci_low: number | null
  negative_ci_high: number | null
  usable: boolean
}

/** 一版证据：version 是重算次数；rows 只给排在前面的几条，全量走 /api/evidence。 */
export interface EvidencePayload {
  version: number
  computed_at: string
  total: number
  usable: number
  rows: EvidenceRow[]
}

/** 一折里一只票的名次：旧打分和新证据分，各把它排到第几。 */
export interface ReplayRank {
  old_rank: number | null
  new_rank: number | null
  old_score: number | null
  new_score: number | null
}

/** 一折的证据由哪几个维度算出来：留一只出去，方向也可能跟着变。 */
export interface ReplayDim {
  dim: string
  weight: number
  direction: number
  label?: string
}

/** 一只票在留一法里的位置：名次按「同一批票、同一套宇宙」算。 */
export interface ReplayStock {
  code: string
  name: string
  dims: ReplayDim[]
  views: Record<string, ReplayRank>
}

/** 一个宇宙的汇总：能买动的 327 只 / 全市场 2773 只。 */
export interface ReplayView {
  key: string
  label: string
  size: number
  folds: number
  ranked_old: number
  paired: number
  old_median_rank: number | null
  new_median_rank: number | null
  old_top10: number
  new_top10: number
}

/** 一个市场的回放：港股 7 折这种。 */
export interface ReplayMarket {
  market: string
  label: string
  buys: number
  skipped?: string
  folds?: number
  dims?: ReplayDim[]
  views?: ReplayView[]
  stocks?: ReplayStock[]
}

/** 灰度回放：最新的那一版。还没算出来时两个字段都可能空。 */
export interface ReplayPayload {
  version?: number
  markets?: ReplayMarket[]
  skipped?: string
}

/** 训练场里已确认的偏好规则：进记忆，不改打分排序。 */
export interface PreferenceTrainingRule {
  id: number
  text: string
  basis: string
  created_at: string
}

/** 记忆文档的一个历史版本（列表里只带预览，看全文再取详情）。 */
export interface MemoryRevision {
  id: number
  source: string
  source_label: string
  summary: string
  preview: string
  chars: number
  created_at: string
  content?: string
}

/** 设置 → 记忆：一份可点击编辑的文档；没保存过时返回按现有记忆拼出的初始内容。 */
export interface MemoryDocument {
  content: string
  updated_at: string
  updated_by: string
  updated_by_label: string
  auto_updated_at: string
  revision_count: number
}

/** 立即整理记忆的返回：文档字段 + 这次有没有更新。 */
export interface MemoryRefreshResult extends MemoryDocument {
  updated: boolean
  skipped: string
  change_summary: string
}

/** 记忆接口返回：页面只展示规则与我说过的；stats / style / evidence / replay 仍随接口返回，页面不展示。 */
export interface PreferenceProfile {
  rules: PreferenceRule[]
  training_rules?: PreferenceTrainingRule[]
  blocked_industries: string[]
  memories: PreferenceNote[]
  stats: PreferenceStats
  style: StyleProfile
  evidence: EvidencePayload
  replay?: ReplayPayload
}

/** 模拟持仓一行：带可卖、现价、昨收、市值、盈亏与当日盈亏。 */
export interface SimPositionItem {
  market: string
  code: string
  name: string
  shares: number
  /** 可卖 = 持仓 − 当日买入（A 股 T+1）− 挂单冻结的卖出股数。 */
  available: number
  /** 仅因 T+1 锁定的股数（不含挂单冻结）。 */
  t1_locked?: number
  avg_cost: number | null
  price: number | null
  prev_close: number | null
  market_value: number | null
  pnl: number | null
  pnl_pct: number | null
  day_pnl: number | null
}

/** 样本进度：至少 20 笔带理由的操作且覆盖 8 只股票。 */
export interface TrainingSample {
  trades: number
  stocks: number
  trade_target: number
  stock_target: number
  ready: boolean
}

/** 模拟账户汇总：四张资产卡 + 持仓 + 费率 + 样本进度。 */
export interface SimAccount {
  exists: boolean
  initial_cash: number | null
  buy_fee_rate: number
  sell_fee_rate: number
  fee_rates: { buy: number; sell: number }
  created_at: string
  cash: number | null
  /** 可用资金 = 现金 − 挂单冻结资金。 */
  available_cash: number | null
  /** 挂单冻结的资金（限价 × 数量 + 预估费用）。 */
  frozen_cash: number
  pending_order_count: number
  position_value: number | null
  total_assets: number | null
  position_ratio: number | null
  cumulative_pnl: number | null
  cumulative_return_pct: number | null
  day_pnl: number | null
  day_return_pct: number | null
  today_trade_count: number
  trade_count: number
  position_count: number
  missing_quotes: number
  positions: SimPositionItem[]
  sample: TrainingSample
  default_initial_cash: number
  reason_tags: string[]
}

/** 一个理由标签的本地统计。 */
export interface TrainingTagStat {
  tag: string
  count: number
  share: number
  buy_count: number
  sell_count: number
  hold_count: number
  pe_n: number
  pe_avg: number | null
  pe_bucket: string
  enough: boolean
}

/** 训练小结：本地统计，不调模型。 */
export interface TrainingSummary {
  exists: boolean
  sample: TrainingSample
  total: number
  by_tag: TrainingTagStat[]
  closed: { count: number; avg_holding_days: number | null; median_holding_days: number | null }
  horizon_filled: number
  horizon_fill_rate: number | null
  invalidation_filled: number
  invalidation_fill_rate: number | null
}

/** 模拟委托：限价挂单，当日有效；成交后写一笔成交（source=sim_order）。 */
export interface SimOrder {
  id: number
  market: string
  code: string
  name: string
  side: 'buy' | 'sell'
  order_type: string
  price: number
  shares: number
  status: 'pending' | 'filled' | 'cancelled' | 'expired'
  order_date: string
  filled_price: number | null
  filled_at: string
  trade_id: number | null
  reason_tag: string
  horizon: string
  invalidation: string
  created_at: string
}

/** 一条规则草案：待确认 / 已确认 / 不要。 */
export interface TrainingRuleItem {
  id: number
  text: string
  basis: string
  target: 'criterion' | 'preference'
  /** sim = 模拟训练场；real = 实盘复盘助手 */
  source: 'sim' | 'real' | string
  criterion_id: number | null
  suggested_value: number | null
  evidence: string[]
  status: 'pending' | 'adopted' | 'dismissed'
  created_at: string
  decided_at: string
  criterion_label: string
  criterion_value: number | null
}

export interface TrainingRulesView {
  pending: TrainingRuleItem[]
  adopted: TrainingRuleItem[]
  dismissed: TrainingRuleItem[]
  generated?: number
}

/** 五档盘口一档：价、量（A 股量单位为手，港股量单位为股）。 */
export interface QuoteLevel {
  price: number
  volume: number
}

/** 模拟下单面板带价：现价 + 摘要字段（开高低 / 量额 / 换手振幅 / 涨跌停）+ 五档盘口。 */
export interface TrainingQuote {
  market: string
  code: string
  name: string
  price: number | null
  prev_close: number | null
  change_pct: number | null
  open: number | null
  high: number | null
  low: number | null
  volume: number | null
  /** 成交额，统一为元。 */
  amount: number | null
  turnover_pct: number | null
  amplitude: number | null
  /** 涨跌停价只有 A 股有；港股为 null。 */
  limit_up: number | null
  limit_down: number | null
  /** 量比：A 股取腾讯 49、港股取 50；取不到为 null。 */
  volume_ratio: number | null
  /** 均价只有 A 股有；港股为 null。 */
  avg_price: number | null
  /** 内盘 / 外盘（手），只有 A 股有；港股为 null。 */
  inner_volume: number | null
  outer_volume: number | null
  /** 流通市值（元）；行情数据展开时显示「流通值」，并除以现价得到流通股。 */
  float_cap: number | null
  /** 52 周最高 / 最低只有港股有；A 股为 null。 */
  week52_high: number | null
  week52_low: number | null
  /** 买一..买五；港股该接口为空数组。 */
  bids: QuoteLevel[]
  /** 卖一..卖五；港股该接口为空数组。 */
  asks: QuoteLevel[]
  as_of: string
  /** 当前是否在交易时段（后端按北京时间判断；前端据此停轮询）。 */
  market_open?: boolean
}

/** 日 K 一根：前复权，价格和成交量都已转成数字。 */
export interface KlineBar {
  date: string
  open: number
  close: number
  high: number
  low: number
  volume: number
}

/** 交易页 K 线数据（日 / 周 / 月）：取不到时 bars 为空数组，source 为空串。 */
export interface KlineData {
  market: string
  code: string
  name: string
  days: number
  period?: 'day' | 'week' | 'month'
  source: string
  as_of: string
  bars: KlineBar[]
  /** 取数异常（源挂了 / 超时）为 true；源正常但没数据为 false */
  error?: boolean
}

/** 分时一根（1 分钟）：价格、均价、成交量（A 股手 / 港股股）、成交额（元）。 */
export interface MinutePoint {
  time: string
  price: number
  avg: number | null
  volume: number
  amount: number
}

/** 交易页当日分时：取不到时 points 为空数组，source 为空串。 */
export interface MinuteData {
  market: string
  code: string
  name: string
  date: string
  prev_close: number | null
  source: string
  points: MinutePoint[]
  /** 取数异常（源挂了 / 超时）为 true；源正常但没数据为 false */
  error?: boolean
}

/** 今天页顶部那条待办：一条信号的事实。 */
export interface SignalItem {
  id: number
  security_id: number
  market: string
  code: string
  name: string
  symbol: string
  title: string
  body: string
  /** 一句话说清为什么提醒你；旧数据解析不出来时为空串 */
  why: string
  level: string
  sent: boolean
  created_at: string
}


/** 筛选器能用的一个指标。 */
export interface ScreenerMetric {
  key: string
  label: string
  group: string
  unit: string
  kind: string
  better: string
  desc: string
}

/** 一条筛选条件：哪个指标、什么关系、多大。 */
export interface ScreenerCondition {
  metric: string
  op: string
  value: number | string
}

/** 后端给出的研究口径预置：点一下载入条件，可继续改。 */
export interface ScreenerResearchPreset {
  key: string
  name: string
  desc: string
  logic: 'and' | 'or'
  conditions: ScreenerCondition[]
  sort: string
  descending: boolean
}

/** 某个市场能用的指标、运算符、默认条件和研究口径预置。 */
export interface ScreenerMetrics {
  market: 'A' | 'HK'
  metrics: ScreenerMetric[]
  operators: { op: string; label: string }[]
  defaults: ScreenerCondition[]
  default_sort: string
  research_presets: ScreenerResearchPreset[]
}

/** 筛出来的一行：面板原始数据 + 我的口径命中数 + 风格分。 */
export interface ScreenerFilterItem {
  code: string
  name: string
  industry?: string
  score?: number
  total?: number
  hits?: string
  style_score?: number
  style_match?: string
  [key: string]: unknown
}

/** 筛选结果：命中数、每条条件之后剩多少、行。 */
export interface ScreenerFilterResult {
  ready: boolean
  counts: { universe: number; passed: number; returned: number }
  steps: {
    metric: string
    label: string
    op: string
    op_label: string
    value: number | string
    remaining: number
  }[]
  items: ScreenerFilterItem[]
  state?: { status: string; stage?: string; elapsed?: number; error?: string }
}

/** 市场榜单一行：面板里榜单表格要用的字段 + 市场。 */
export interface ScreenerMoverItem {
  market: 'A' | 'HK' | string
  code: string
  name: string
  industry?: string | null
  price?: number | null
  change_pct?: number | null
  amount?: number | null
  turnover_pct?: number | null
  market_cap?: number | null
  pe_ttm?: number | null
  dividend_yield_pct?: number | null
  [key: string]: unknown
}

/** 市场榜单结果：面板没拉好时 ready=false，只带 state。 */
export interface ScreenerMoversResult {
  ready: boolean
  list?: string
  items?: ScreenerMoverItem[]
  counts?: { universe: number; returned: number }
  generated_at?: string
  period?: string
  market?: string
  state?: { status: string; stage?: string; elapsed?: number; error?: string }
}

/** 每日筛选一条命中：规则 + 市场 + 代码 + 快照 + 标注（缺数据 / 已在自选 / 已持仓 / 金融）。 */
export interface DailyScreenItem {
  id: number
  rank: number
  market: string
  code: string
  name: string
  industry: string
  scan_date: string
  snapshot: Record<string, unknown>
  notes: string[]
}

/** 每日筛选某条规则某市场的最新结果（默认前 20，可展开全部）。 */
export interface DailyScreenResponse {
  rule: string
  rule_label: string
  market: string
  market_label: string
  available: boolean
  scan_date: string
  total: number
  offset: number
  limit: number
  items: DailyScreenItem[]
  notes: string[]
  run_detail: string
  run_at: string
}

/** 每日筛选规则清单与各规则各市场最新条数（今天页摘要用）。 */
export interface DailyScreenOverview {
  scan_date: string
  counts: Record<string, Record<string, number>>
  rules: { key: string; label: string; short: string; markets: string[] }[]
  run_detail: string
  run_at: string
}

/** 当前持仓：股数、成本、首次买入日。 */
export interface PositionItem {
  market: string
  code: string
  name: string
  shares: number
  avg_cost: number | null
  invested: number
  first_buy_date: string
  last_date: string
  note: string
  /** 券商快照才有：市值、来源、快照日期、剩余成本。 */
  cost?: number
  invested_total?: number
  market_value?: number | null
  source?: string
  as_of?: string
}

/** 行为特征：本地统计出来的事实。 */
export interface ProfileFeatures {
  trade_count: number
  buy_count: number
  sell_count: number
  hold_count: number
  position_count: number
  first_trade_date: string
  last_trade_date: string
  invested_total: number
  pe_percentile_median: number | null
  pe_percentile_covered: number
  pb_percentile_median: number | null
  pe_cheap_share: number | null
  industries: Record<string, number>
  research_gap_median: number | null
  research_gap_count: number
  holding_days_median: number | null
  holding_days_max: number | null
  closed_count: number
  realized_avg_pct: number | null
  realized_win_rate: number | null
}

/** 一份画像快照：记下某一刻我的行为事实。 */
export interface ProfileSnapshotItem {
  id: number
  trade_count: number
  summary: string
  model: string
  created_at: string
}

/** 我的画像：事实 + 一段人话。 */
export interface ProfileView {
  features: ProfileFeatures
  summary: string
  snapshot: ProfileSnapshotItem | null
}

/** 一份流水的解析预览：先给人看，再入库。 */
export interface TradeImportPreview {
  filename: string
  encoding: string
  header_row: number
  columns: Record<string, string>
  missing: string[]
  total: number
  counts: Record<string, number>
  warnings: string[]
  has_deal_id: boolean
  preview: {
    trade_date: string
    code: string
    name: string
    side: string
    raw_side: string
    price: number | null
    shares: number | null
    amount: number | null
    warning?: string
  }[]
}

/** 导入结果。 */
export interface TradeImportResult {
  inserted: number
  claimed: number
  skipped: number
  skipped_other: number
  total: number
  counts: Record<string, number>
  warnings: string[]
}

/** 按代码建档后返回的标的身份：够打开个股页，不含自选状态。 */
export interface OpenedSecurity {
  id: number
  market: string
  code: string
  symbol: string
  name: string
}

/** 挂在判断下的证据：出处 + 原文 + 它挂在哪条判断上。 */

/** 股票搜索结果（标的池）。id 是 security_universe.id，加自选时带上去。 */
export interface SecuritySearchItem {
  id: number | null
  market: string
  code: string
  symbol: string
  name: string
  industry: string
  /** REIT 的文字类型提示（仅展示，不参与任何算法）；非 REIT 为空串。 */
  reit_type?: string
}

/** 保存下来的筛选方案。 */
export interface ScreenerPreset {
  id: number
  name: string
  market: 'A' | 'HK'
  conditions: ScreenerCondition[]
  logic: 'and' | 'or'
  sort: string
  descending: boolean
  created_at: string
}

/** 价格提醒列表。 */
export interface TriggerListData {
  triggers: TriggerItem[]
  events: TriggerEventItem[]
  poll_minutes: number
}

/** 行业清单。 */
export interface IndustryCatalog {
  market: string
  items: { level1: string; level2: string; count: number }[]
  coverage: { universe: number; mapped: number; pending: number }
}

/** 某个行业的成分股（带面板指标）。 */
export interface IndustryCandidates {
  status: 'ready' | 'building' | 'empty'
  market?: string
  level1?: string
  level2?: string
  members: number
  columns: { key: string; label: string; unit: string }[]
  rows: Record<string, string | number | null>[]
}

/** AI 投资助理：一段对话（只读问答）。 */
export interface AssistantConversation {
  id: number
  title: string
  security_id: number | null
  created_at: string
  updated_at: string
  message_count: number
}

/** AI 投资助理：回答引用的一个来源；能定位的带跳转目标与悬停说明。 */
export interface AssistantSource {
  label: string
  target?: string
  hint?: string
  security_id?: number
}

/** AI 投资助理：一条消息。sources 是来源标签（兼容旧消息），source_items 带跳转目标与说明。 */
export interface AssistantMessageItem {
  id: number
  role: 'user' | 'assistant'
  content: string
  sources: string[]
  source_items?: AssistantSource[]
  model: string
  created_at: string
}

/** AI 投资助理：会话详情（含全部消息）。 */
export interface AssistantConversationDetail extends AssistantConversation {
  messages: AssistantMessageItem[]
}

/** AI 投资助理：一张待用户确认的到价提醒建议卡（确认前不写库）。 */
export interface TriggerProposal {
  action: 'create_trigger'
  security_id: number
  security_name: string
  security_symbol: string
  market: string
  code: string
  direction: TriggerDirection
  target_price: number
  note: string
}

/** AI 投资助理：一张记忆纠正确认卡（带日期和用户原话，点确认才写进「偏好与纠正」）。 */
export interface MemoryCorrectionProposal {
  action: 'correct_memory'
  section: string
  date: string
  quote: string
  content: string
}

/** AI 投资助理：一张补登记确认卡（只生成了待批准记录，点确认才写标的表）。 */
export interface SecurityRegistrationProposal {
  action: 'register_security'
  request_id: number
  code: string
  symbol: string
  name: string
  market: string
  proposed_industry: string
  reason: string
  expires_at?: string | null
}

export type AssistantProposal =
  | TriggerProposal
  | MemoryCorrectionProposal
  | SecurityRegistrationProposal

export type SecurityRegistrationStatus =
  | 'pending'
  | 'approved'
  | 'rejected'
  | 'expired'
  | 'revoked'

/** 标的补登记记录（设置 → 标的补登记记录，只主人可见）。 */
export interface SecurityRegistrationRecord {
  id: number
  market: string
  code: string
  symbol: string
  name: string
  proposed_industry: string
  requester: string
  requester_user_id: number | null
  conversation_id: number | null
  message_id: number | null
  reason: string
  status: SecurityRegistrationStatus
  created_at: string | null
  expires_at: string | null
  decided_by: string
  decided_at: string | null
  revoked_by: string
  revoked_at: string | null
  security_id: number | null
  can_revoke: boolean
}

export interface SecurityRegistrationApproveResult {
  ok: boolean
  record: SecurityRegistrationRecord
  security: {
    id: number
    market: string
    code: string
    symbol: string
    name: string
    industry: string
  } | null
}

export interface SecurityRegistrationRevokeResult {
  ok: boolean
  record: SecurityRegistrationRecord
  result: {
    revoked: boolean
    already_revoked: boolean
    security_kept: boolean
    references: string[]
  }
}

/** AI 投资助理：一张权限申请卡（用户点「允许，长期有效」后才生效）。 */
export interface PermissionRequest {
  permission: string
  label: string
  description: string
  reason: string
}

/** AI 投资助理：SSE 流式事件。 */
export type AssistantEvent =
  | {
      type: 'start'
      conversation_id: number
      title: string
      context_label: string
      sources: string[]
      source_items?: AssistantSource[]
      model: string
    }
  | { type: 'delta'; text: string }
  | { type: 'error'; detail: string }
  | {
      type: 'done'
      conversation_id: number
      message_id: number | null
      sources: string[]
      source_items?: AssistantSource[]
    }
  | { type: 'tool'; name: string; label: string }
  | { type: 'proposal'; proposal: AssistantProposal }
  | { type: 'permission_request'; request: PermissionRequest }

/** 我的框架：一条生效的只读规则。 */
export interface FrameworkRule {
  id: string
  layer: string
  layer_key: string
  title: string
  detail: string
  source: string
  updated_at: string
}

/** 我的框架：一层（选股口径 / 交易纪律 / 研究标准 / 边界与沟通）。 */
export interface FrameworkLayer {
  key: string
  title: string
  count: number
  items: FrameworkRule[]
}

/** 我的框架：待确认候选（只来自助理回答下的「记进框架」，暂不生效）。 */
export interface FrameworkCandidate {
  id: number
  source: string
  kind: string
  text: string
  status: string
  framework_version: number
  created_at: string
}

/** 我的框架：一条待确认建议（口径建议 / 训练场草案 / 助理候选统一形状）。 */
export interface FrameworkSuggestion {
  id: string
  source: 'criteria' | 'training' | 'candidate'
  source_label: string
  title: string
  detail: string
  sample: string
  effect: string
  evidence: string[]
  event_ids: number[]
  created_at: string
}

/** 我的框架：一条规则近 90 天的事实回看（只读）。 */
export interface FrameworkLookbackItem {
  id: string
  layer: string
  title: string
  cited: number | null
  actions: number | null
  exceptions: number | null
  facts: string[]
  text: string
}

/** 我的框架：近 90 天回看（覆盖当前四层每条规则）。 */
export interface FrameworkLookback {
  window_days: number
  items: FrameworkLookbackItem[]
}

/** 我的框架：当前版本快照。 */
export interface FrameworkData {
  version: number
  digest: string
  trigger: string
  created_at: string
  total: number
  layers: FrameworkLayer[]
  candidates: FrameworkCandidate[]
  suggestions: FrameworkSuggestion[]
  lookback: FrameworkLookback
}

/** 研报对照框架：一条规则的三态结论 + 事实句。 */
export interface FrameworkCheckItem {
  id: string
  title: string
  verdict: 'met' | 'unmet' | 'missing'
  fact: string
}

export interface FrameworkCheckGroup {
  layer: string
  items: FrameworkCheckItem[]
}

export interface FrameworkCheck {
  version: number
  summary: { met: number; unmet: number; missing: number }
  groups: FrameworkCheckGroup[]
}

/** 复盘差距卡：近 90 天「说的 vs 做的」。 */
export interface FrameworkGapSaid {
  criteria: number
  preference_notes: number
  training_rules: number
}

export interface FrameworkGapTag {
  tag: string
  count: number
}

export interface FrameworkGapDone {
  trades: number
  real: number
  sim: number
  judged: number
  tagged: number
  horizon_filled: number
  invalidation_filled: number
  horizon_fill_rate: number | null
  invalidation_fill_rate: number | null
  by_tag: FrameworkGapTag[]
  closed_count: number
  median_holding_days: number | null
  exception_sample: number
  exceptions: number
}

export interface FrameworkGap {
  window_days: number
  said: FrameworkGapSaid
  done: FrameworkGapDone
  findings: string[]
}

/** 熟悉度指标：可复算的分子 / 分母 + 比率（无样本为 null → —）。 */
export interface FamiliarityMetric {
  key: string
  label: string
  rate: number | null
  numerator: number
  denominator: number
  detail: string
  window_days: number
}

/** 实盘复盘事实（全部记录）：与「我的画像」同口径，已实现收益/胜率来自 FIFO 配对。 */
export interface RealReviewFacts {
  trade_count: number
  buy_count: number
  sell_count: number
  position_count: number
  first_trade_date: string
  last_trade_date: string
  closed_count: number
  realized_avg_pct: number | null
  realized_win_rate: number | null
  holding_days_median: number | null
  holding_days_max: number | null
}

export interface FrameworkInsight {
  window_days: number
  gap: FrameworkGap
  familiarity: FamiliarityMetric[]
  real: RealReviewFacts
}


/** 应用内单账号登录的用户信息。 */
export interface AuthUserInfo {
  id: number
  username: string
  display_name: string
  role: string
}

/** 主人管理页账号资料：接口永不返回密码或密码哈希。 */
export interface AdminUser {
  id: number
  username: string
  display_name: string
  role: string
  disabled: boolean
  created_at: string | null
  last_login_at: string | null
}

export interface AuthMe {
  authenticated: boolean
  auth_enabled: boolean
  user: AuthUserInfo | null
}


/** 智能体活动关联到的一件产出：今日推荐 / 计划 / 阻碍 / 记忆版本 / 研究报告。 */
export interface ActivityOutput {
  type: 'plan' | 'blocker' | 'today_item' | 'memory' | 'research' | string
  label: string
  id: number
  title: string
  href: string
  security_id: number | null
  status: string
}

/** 我对某一条智能体活动的表态：符合预期 / 不符合。 */
export interface ActivityFeedback {
  verdict: 'fit' | 'unfit' | string
  note: string
  updated_at: string
}

/** 一条智能体轮次（定时或手动），带产出关联与我的反馈。 */
export interface ActivityItem {
  id: number
  kind: string
  kind_label: string
  job_name: string
  status: string
  outcome: 'active' | 'quiet' | 'failed' | 'running' | 'cancelled' | string
  trigger: 'scheduled' | 'manual' | string
  title: string
  detail: string
  started_at: string
  finished_at: string
  duration_ms: number | null
  security_id: number | null
  outputs: ActivityOutput[]
  output_count: number
  feedback: ActivityFeedback | null
}

/** 一类智能体的节奏：最近一次运行、最近有产出与时间窗内统计。 */
export interface ActivityAgent {
  key: string
  label: string
  cadence: string
  status: 'ok' | 'stale' | 'failed' | 'no_key' | 'running' | 'never' | string
  status_label: string
  last_run_at: string
  last_status: string
  last_success_at: string
  last_active_at: string
  last_detail: string
  recent_total: number
  recent_active: number
  recent_quiet: number
  recent_failed: number
}

export interface ActivitySummary {
  total: number
  active: number
  quiet: number
  failed: number
  running: number
  cancelled: number
  manual: number
  fit: number
  unfit: number
}

/** 自主任务账本里的一条：内核给自己安排的事。 */
export interface AgentTaskItem {
  id: number
  title: string
  reason: string
  kind: 'deep_research' | 'industry_scan' | string
  kind_label: string
  status: 'queued' | 'running' | 'done' | 'failed' | 'dropped' | string
  status_label: string
  due_at: string
  created_at: string
  started_at: string
  finished_at: string
  result: string
  created_by: string
  /** 任务来源：agent = 内核安排；valuation_signal / price_trigger = 触发路由 */
  source?: string
  source_label?: string
  attempts: number
}

/** 常驻内核概况：开关、下次醒来、今日唤醒次数与行程。 */
export interface ActivityAutonomy {
  enabled: boolean
  status: 'ok' | 'paused' | 'running' | 'failed' | 'no_key' | string
  status_label: string
  next_wake_at: string
  wake_reason: string
  last_wake_at: string
  last_summary: string
  last_status: string
  today_wakes: number
  max_wakes_per_day: number
  tasks: AgentTaskItem[]
  recent_tasks: AgentTaskItem[]
}

/** GET /api/agent-activity：摘要 + 每类节奏 + 自主运行 + 活动时间线。 */
export interface ActivityOverview {
  generated_at: string
  days: number
  include_quiet: boolean
  summary: ActivitySummary
  agents: ActivityAgent[]
  autonomy: ActivityAutonomy
  items: ActivityItem[]
  truncated: boolean
}

/** 公募 REIT「按假设算账」：每条来源记类型与备注（公告要标题和链接、行情要行情时间）。 */
export interface ReitSource {
  kind?: 'manual' | 'announcement' | 'quote'
  note?: string
  title?: string
  url?: string
  as_of?: string
  [key: string]: unknown
}

/** 一档情景：名字 + 逐年一串年份与现金流（元/份）+ 可选最后一年额外回收，不套公式。 */
export interface ReitValuationScenarioInput {
  name: string
  years: number[]
  cashflows: number[]
  terminal_value?: number | null
}

/** 试算 / 保存方案的请求体（只带要用的字段）。 */
export interface ReitValuationPayload {
  security_id?: number | null
  name?: string
  maturity_year?: number | null
  scenarios?: ReitValuationScenarioInput[] | null
  discount_rate_low?: number | null
  discount_rate_high?: number | null
  default_buy_price?: number | null
  sources?: Record<string, ReitSource | string>
  target_returns?: number[] | null
}

/** 已保存的假设方案（GET /api/reit-valuations/profiles）。 */
export interface ReitValuationProfile {
  id: number
  name: string
  security: { id: number; market: string; code: string; symbol: string; name: string; industry: string } | null
  maturity_year: number | null
  scenarios: ReitValuationScenarioInput[]
  discount_rate_low: number
  discount_rate_high: number
  discount_range: [number, number]
  default_buy_price: number | null
  sources: Record<string, ReitSource | string>
  version: number
  created_at: string | null
  updated_at: string | null
}

/** 目标年化对应的门槛价：要拿到这个年化，最多出多少钱。 */
export interface ReitTargetPrice {
  target_return: number
  max_price: number
}

/** 一档情景算出来的数。 */
export interface ReitScenarioResult {
  name: string
  years: number[]
  cashflows: number[]
  terminal_value?: number
  present_value_range: { low: number; high: number }
  irr_percent: number | null
  target_prices: ReitTargetPrice[]
}

/** 官方指数对照（找股页顶部卡片）：每条指数的点位、区间涨跌、银行 / 四大行权重。 */
export interface OfficialIndexQuote {
  status: 'ok' | 'cached' | 'unavailable'
  last: number | null
  change_pct: number | null
  as_of: string | null
  source: string
}

export interface OfficialIndexReturns {
  status: 'ok' | 'unavailable'
  one_month_pct: number | null
  ytd_pct: number | null
  one_year_pct: number | null
  as_of: string | null
}

export interface OfficialIndexWeights {
  status: 'ok' | 'cached' | 'unavailable'
  bank_pct: number | null
  big4_pct: number | null
  as_of: string | null
  source_name: string
  source_url: string
  data_url: string
  note: string
}

export interface OfficialIndexItem {
  market: 'A' | 'HK'
  code: string
  name: string
  symbol: string
  official_url: string
  quote: OfficialIndexQuote
  returns: OfficialIndexReturns
  weights: OfficialIndexWeights
}

export interface OfficialIndexesData {
  generated_at: string
  notes: { big4: string; quote: string }
  items: OfficialIndexItem[]
}

/** POST /api/reit-valuations/calculate：缺项时 ready=false + missing；有数时带 result_name。 */
export interface ReitValuationResult {
  ready: boolean
  result_name: string
  disclaimer: string
  missing: string[]
  message?: string
  warnings?: string[]
  scenarios?: ReitScenarioResult[]
  inputs?: { default_buy_price?: number | null; target_returns?: number[] }
  algorithm_version?: string
  run_id?: number | null
  profile_id?: number | null
  created_at?: string | null
}


/** 研究工作台（批 3 前端）：项目、步骤、资料与自动收集进度。 */
export interface ResearchSecurityBrief {
  id: number
  market: string
  code: string
  symbol: string
  name: string
  industry: string
}

export interface ResearchProjectCounts {
  steps_total: number
  steps_done: number
  materials: number
  watch_items: number
  note_chars: number
}

export interface ResearchProject {
  id: number
  security_id: number
  security: ResearchSecurityBrief | null
  status: string
  status_label: string
  last_researched_at: string | null
  next_review_date: string | null
  missing_note: string
  created_from: string
  counts: ResearchProjectCounts
  created_at: string | null
  updated_at: string | null
  created?: boolean
}

export interface ResearchStep {
  id: number
  project_id: number
  position: number
  question: string
  material_hint: string
  source_hint: string
  pass_criteria: string
  done: boolean
  done_at: string | null
  created_at: string | null
  updated_at: string | null
}

export interface ResearchMaterial {
  id: number
  project_id: number
  category: string
  category_label: string
  title: string
  source: string
  fetched_at: string | null
  url: string
  document_id: number | null
  file_path: string
  mime_type: string
  size_bytes: number
  sha256: string
  evidence_level: string
  evidence_label: string
  user_provided: boolean
  has_content: boolean
  content_chars: number
  created_at: string | null
  updated_at: string | null
  content?: string
}

export interface ResearchCollectStatus {
  status: 'idle' | 'running' | 'cancelling' | 'success' | 'failed' | 'cancelled' | string
  running: boolean
  cancelling: boolean
  step: number
  total: number
  stage: string
  detail: string
  steps: string[]
  new_count: number
  skipped_count: number
  missing_count: number
  started_at: string | null
  updated_at: string | null
  elapsed_seconds: number
}

/** 研究工作台（批 4 前端）：笔记、改动历史、要盯的事与步骤表。 */
export interface ResearchNote {
  id: number | null
  project_id: number
  exists: boolean
  content: string
  chars: number
  max_chars: number
  history_count: number
  created_at: string | null
  updated_at: string | null
  changed?: boolean
}

export interface ResearchNoteRevision {
  version: number
  source: string
  summary: string
  preview: string
  chars: number
  created_at: string
  content?: string
}

export interface ResearchWatchItem {
  id: number
  project_id: number
  content: string
  due_date: string | null
  converted_to_checkpoint: boolean
  checkpoint_id: number | null
  converted_at: string | null
  created_at: string | null
  updated_at: string | null
}

export interface ResearchStepsTable {
  project_id: number
  total: number
  markdown: string
}

/** 机会邮件（第 3 批底座 + 第 4 批流水线）：设置页开关、通道 / 预算 / 流水线 / 缓存与检查留痕。 */
export interface OpportunityPipelineStage {
  key: string
  label: string
  model: string
}

export interface OpportunityPipelineCache {
  enabled: boolean
  ttl_hours: number
  failure_ttl_minutes: number
  entries: number
  active: number
  expired: number
  hits: number
  failed_entries: number
  last_hit_at: string
}

export interface OpportunityFuelConversion {
  env_name: string
  factor_per_1k_tokens: number
  unit: string
  source: string
  provider_field_supported: boolean
  note: string
}

export interface OpportunityLayerUsage {
  layer: string
  layer_label: string
  calls: number
  input_tokens: number
  output_tokens: number
  total_tokens: number
  fuel_units: number
}

export interface OpportunityPipelineStatus {
  ready: boolean
  version: string
  stages: OpportunityPipelineStage[]
  token_estimates: Record<string, number>
  cache: OpportunityPipelineCache
  fuel_conversion: OpportunityFuelConversion
  usage_today: OpportunityLayerUsage[]
}

export interface OpportunityMailBudget {
  configured: boolean
  status: string
  message: string
  daily_fuel_budget: number
  used_fuel: number
  remaining_fuel: number
  day: string
  unit: string
  monthly_reference_fuel: number
  env_name: string
  used_tokens: number
  calls: number
}

export interface OpportunityMailChannel {
  configured: boolean
  host: string
  port: number
  to_masked: string
  source: string
  env_file: string
  env_file_exists: boolean
  error: string
}

export interface OpportunityMailRun {
  id: number
  status: string
  reason: string
  candidate_count: number
  sent_count: number
  skipped_dedup: number
  skipped_dismissed: number
  fuel_budget: number
  fuel_used: number
  budget_day: string
  ran_at: string
  detail: Record<string, unknown>
}

export interface OpportunityMailSchedule {
  hours: number[]
  minute: number
  timezone: string
  label: string
  next_run_at: string
  next_run_label: string
}

export interface OpportunityWatchAnalystFile {
  path: string
  exists: boolean
  loaded: boolean
  count: number
  skipped: number
  error: string
}

export interface OpportunityWatchStatus {
  total: number
  sources: Record<string, number>
  from_watchlist: number
  from_positions: number
  from_analyst: number
  analyst_file: OpportunityWatchAnalystFile
  baseline_at: string
  last_notified_at: string
  notified_events: number
  cooldown_days: number
  rule_dedup_days: number
  price_move_pct: number
  valuation_percentile_points: number
  default_percentile_threshold: number
  now: string
}

export interface OpportunityMailStatus {
  enabled: boolean
  default_enabled: boolean
  switch_key: string
  schedule: OpportunityMailSchedule
  watch: OpportunityWatchStatus
  mail_channel: OpportunityMailChannel
  budget: OpportunityMailBudget
  pipeline_ready: boolean
  pipeline_note: string
  pipeline: OpportunityPipelineStatus
  max_items_per_email: number
  dedup_days: number
  disclaimer: string
  last_run: OpportunityMailRun | null
  runs: OpportunityMailRun[]
}

export interface OpportunityMailTestResult {
  ok: boolean
  detail: string
  receipt: string
  subject: string
  to_masked: string
}
