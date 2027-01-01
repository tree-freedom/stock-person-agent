import type { DailyScreenOverview, DailyScreenResponse, ActivityAutonomy, ActivityFeedback, ActivityOverview, AdminUser, AssistantConversation, AssistantConversationDetail, AssistantEvent, AuthMe, BackupInfo, BlockerItem, BriefData, CheckpointItem, ClaimItem, ConnectionItem, ConnectionsData, CriterionItem, CriterionSuggestion, CriterionUpdateResult, DashboardData, DataSourceHealth, FeishuConnectSession, FeishuIntegrationStatus, FrameworkCandidate, FrameworkData, FrameworkInsight, IndustryCandidates, IndustryCatalog, KlineData, LlmProfilePayload, LlmRuntimeSettings, MemoryDocument, MemoryRefreshResult, MemoryRevision, MinuteData, ModelRoleConfig, NoticesData, OpenedSecurity, PendingSignal, PlanItem, PlansRefreshResult, PreferenceNote, PreferenceProfile, ProfileView, ResearchStatus, ScreenerCondition, ScreenerFilterResult, ScreenerMetrics, ScreenerMoversResult, ScreenerPreset, FinancialsData, PeersData, ReturnsData, SecurityDetailData, SecuritySearchItem, StatsData, SentinelCandidateItem, SentinelEchoSummary, SentinelFeedbackResult, SentinelScanStatus, SentinelSnapshot, SettingsData, SimAccount, SimOrder, ThesisData, TodayFeedItem, TodayFeedRefreshResult, TodoFeedbackResult, TradeImportPreview, TradeImportResult, TradeItem, TrainingQuote, TrainingRuleItem, TrainingRulesView, TrainingSummary, PositionItem, TriggerDirection, TriggerItem, TriggerListData, TriggerStatus, WatchingSummary, WatchlistItem, ReitValuationPayload, ReitValuationProfile, ReitValuationResult, OfficialIndexesData, SecurityRegistrationRecord, SecurityRegistrationApproveResult, SecurityRegistrationRevokeResult, ResearchCollectStatus, ResearchMaterial, ResearchNote, ResearchNoteRevision, ResearchProject, ResearchStep, ResearchStepsTable, ResearchWatchItem, OpportunityMailStatus, OpportunityMailTestResult } from './types'

// 公网挂在 /stock-agent/ 下时，API 也要带同一前缀；本地根路径时 BASE 为空串。
const BASE = import.meta.env.BASE_URL.replace(/\/$/, '')

export class ApiError extends Error {
  status: number
  constructor(message: string, status: number) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

function pathOnly(url: string) {
  return url.split('?')[0]
}

function notifyUnauthorized(url: string) {
  if (pathOnly(url).startsWith('/api/auth/')) return
  if (typeof window !== 'undefined') window.dispatchEvent(new Event('sa-unauthorized'))
}

async function request<T>(url: string, options?: RequestInit): Promise<T> {
  const response = await fetch(`${BASE}${url}`, {
    headers: { 'Content-Type': 'application/json', ...(options?.headers || {}) },
    ...options,
  })
  if (!response.ok) {
    const payload = await response.json().catch(() => ({ detail: response.statusText }))
    if (response.status === 401) notifyUnauthorized(url)
    throw new ApiError(payload.detail || '请求失败', response.status)
  }
  return response.json()
}

/** 上传文件：FormData 不能带 application/json 的 Content-Type。 */
async function upload<T>(url: string, file: File): Promise<T> {
  const body = new FormData()
  body.append('file', file)
  const response = await fetch(`${BASE}${url}`, { method: 'POST', body })
  if (!response.ok) {
    const payload = await response.json().catch(() => ({ detail: response.statusText }))
    if (response.status === 401) notifyUnauthorized(url)
    throw new ApiError(payload.detail || '上传失败', response.status)
  }
  return response.json()
}

export const api = {
  // 应用内单账号登录：登录 / 退出 / 当前身份
  authMe: () => request<AuthMe>('/api/auth/me'),
  authLogin: (username: string, password: string) =>
    request<AuthMe>('/api/auth/login', {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    }),
  authLogout: () => request<{ ok: boolean }>('/api/auth/logout', { method: 'POST' }),
  // 主人管理：账号列表、建号、停用/启用、改角色、重置密码；响应不含密码
  adminUsers: () => request<{ items: AdminUser[] }>('/api/admin/users'),
  adminCreateUser: (payload: {
    username: string
    password: string
    role: 'user' | 'test'
    display_name?: string
  }) =>
    request<AdminUser>('/api/admin/users', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  adminUpdateUser: (
    id: number,
    payload: { role?: 'user' | 'test'; disabled?: boolean },
  ) =>
    request<AdminUser>(`/api/admin/users/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  adminResetPassword: (id: number, password: string) =>
    request<{ ok: boolean; user: AdminUser }>(`/api/admin/users/${id}/reset-password`, {
      method: 'POST',
      body: JSON.stringify({ password }),
    }),
  dashboard: () => request<DashboardData>('/api/dashboard'),
  // 找股页顶部「官方指数对照」：六条官方指数行情与银行 / 四大行权重
  officialIndexes: () => request<OfficialIndexesData>('/api/market/official-indexes'),
  // 智能体活动：定时/手动轮次、节奏摘要、产出关联与我的表态
  agentActivity: (days = 7, includeQuiet = false) =>
    request<ActivityOverview>(`/api/agent-activity?days=${days}&include_quiet=${includeQuiet}`),
  activityFeedback: (runId: number, verdict: 'fit' | 'unfit', note = '') =>
    request<ActivityFeedback>(`/api/agent-activity/${runId}/feedback`, {
      method: 'POST',
      body: JSON.stringify({ verdict, note }),
    }),
  // 常驻内核：暂停 / 恢复与手动唤醒
  agentKernelToggle: (enabled: boolean) =>
    request<ActivityAutonomy>('/api/agent-kernel/toggle', {
      method: 'POST',
      body: JSON.stringify({ enabled }),
    }),
  agentKernelWake: () =>
    request<ActivityAutonomy>('/api/agent-kernel/wake', { method: 'POST' }),
  // 计划与阻碍：智能体维护的观察 / 研究 / 待确认下一步，以及卡住的事
  plans: () => request<{ items: PlanItem[]; blockers: BlockerItem[] }>('/api/plans'),
  refreshPlans: () => request<PlansRefreshResult>('/api/plans/refresh', { method: 'POST' }),
  blockerStatus: (id: number, status: 'done' | 'dismissed') =>
    request<BlockerItem>('/api/blockers/' + id, {
      method: 'PATCH',
      body: JSON.stringify({ status }),
    }),
  // 今日推荐信息流：按今天的候选池生成，逐条表态
  refreshTodayFeed: () => request<TodayFeedRefreshResult>('/api/today/refresh', { method: 'POST' }),
  todayItemStatus: (id: number, status: 'handled' | 'dismissed') =>
    request<TodayFeedItem>('/api/today/items/' + id, {
      method: 'PATCH',
      body: JSON.stringify({ status }),
    }),
  // 待办页统一表态：知道了 / 不用了（可选原因与一句原话），写反馈日志与偏好原话
  todoFeedback: (payload: {
    target_type: 'today_item' | 'blocker' | 'alert' | 'trigger_event'
    target_id: number
    action: 'handled' | 'dismissed'
    reason?: string
    text?: string
  }) =>
    request<TodoFeedbackResult>('/api/todo/feedback', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  // 撤销刚才的表态：恢复待办状态并停用关联原话（不删行）
  todoFeedbackUndo: (id: number) =>
    request<{ ok: boolean; restored: boolean; feedback: TodoFeedbackResult }>(
      '/api/todo/feedback/' + id + '/undo',
      { method: 'POST' },
    ),
  // 自选资讯：全部公告（含已处理）按时间倒序分页，可按公司筛选
  notices: (page = 1, pageSize = 20, securityId?: number | null) =>
    request<NoticesData>(
      `/api/notices?page=${page}&page_size=${pageSize}${securityId != null ? `&security_id=${securityId}` : ''}`,
    ),
  // 轻量探活：给页面判断「模型配了没有」用，不等 /api/settings 走网关
  health: () => request<{ ark_configured: boolean }>('/api/health'),
  // 503 也要把 body 读出来，否则页面拿不到"哪个源挂了"的说明
  datasourceHealth: async (live = false): Promise<DataSourceHealth> => {
    const response = await fetch(`${BASE}/api/datasource/health${live ? '?live=1' : ''}`)
    const payload = await response.json().catch(() => null)
    if (!payload) throw new Error('数据源体检接口不可用')
    return payload as DataSourceHealth
  },
  security: (id: string) => request<SecurityDetailData>(`/api/securities/${id}`),
  backup: () =>
    request<{ ok: boolean; file: string; size: number; removed: number }>('/api/backup', {
      method: 'POST',
    }),
  backupStatus: () =>
    request<{ latest: BackupInfo | null; keep: number }>('/api/backup'),
  research: (id: number) =>
    request<{ ok: boolean; message: string }>(`/api/securities/${id}/research`, { method: 'POST' }),
  cancelResearch: (id: number) =>
    request<{ ok: boolean; message: string }>(`/api/securities/${id}/research/cancel`, {
      method: 'POST',
    }),
  researchStatus: (id: number | string) =>
    request<ResearchStatus>(`/api/securities/${id}/research/status`),
  thesis: (id: number | string) => request<ThesisData>(`/api/securities/${id}/thesis`),
  updateCheckpoint: (id: number, status: string, note = '') =>
    request<CheckpointItem>(`/api/checkpoints/${id}`, {
      method: 'PATCH',
      body: JSON.stringify({ status, note }),
    }),
  brief: (id: number | string) => request<BriefData>(`/api/securities/${id}/brief`),
  // 个股页四块增量信息：周期表现 / 关键统计 / 财务趋势 / 同行比较
  securityReturns: (id: number | string) =>
    request<ReturnsData>(`/api/securities/${id}/returns`),
  securityStats: (id: number | string) =>
    request<StatsData>(`/api/securities/${id}/stats`),
  securityFinancials: (id: number | string) =>
    request<FinancialsData>(`/api/securities/${id}/financials`),
  securityPeers: (id: number | string) => request<PeersData>(`/api/securities/${id}/peers`),
  securityClaims: (id: number | string) => request<{ items: ClaimItem[] }>('/api/securities/' + id + '/claims'),
  // 连接中心：通知渠道 / 模型服务 / 数据源凭据（连接优先，环境变量兜底）
  connections: () => request<ConnectionsData>('/api/connections'),
  saveConnection: (kind: string, payload: Record<string, string>) =>
    request<{ ok: boolean; item: ConnectionItem }>(`/api/connections/${kind}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  deleteConnection: (kind: string) =>
    request<{ ok: boolean; item: ConnectionItem }>(`/api/connections/${kind}`, { method: 'DELETE' }),
  testConnection: (kind: string) =>
    request<{ ok: boolean; message: string }>(`/api/connections/${kind}/test`, { method: 'POST' }),
  // 模型服务多档案：增删改与按档案真实测试；密钥只写不读
  createLlmProfile: (payload: LlmProfilePayload) =>
    request<{ ok: boolean; item: ConnectionItem }>('/api/connections/llm/profiles', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateLlmProfile: (profileId: string, payload: LlmProfilePayload) =>
    request<{ ok: boolean; item: ConnectionItem }>(
      `/api/connections/llm/profiles/${encodeURIComponent(profileId)}`,
      { method: 'PUT', body: JSON.stringify(payload) },
    ),
  deleteLlmProfile: (profileId: string) =>
    request<{ ok: boolean; item: ConnectionItem }>(
      `/api/connections/llm/profiles/${encodeURIComponent(profileId)}`,
      { method: 'DELETE' },
    ),
  testLlmProfile: (profileId: string) =>
    request<{ ok: boolean; message: string }>(
      `/api/connections/llm/profiles/${encodeURIComponent(profileId)}/test`,
      { method: 'POST' },
    ),
  testFeishu: () => request<{ ok: boolean }>('/api/feishu/test', { method: 'POST' }),
  feishuStatus: () => request<FeishuIntegrationStatus>('/api/feishu/status'),
  connectFeishu: () => request<FeishuConnectSession>('/api/feishu/connect', { method: 'POST' }),
  feishuConnectStatus: (sessionId: string) => request<FeishuConnectSession>(`/api/feishu/connect/${sessionId}`),
  disconnectFeishu: () => request<{ ok: boolean }>('/api/feishu/connection', { method: 'DELETE' }),
  // 我的口径：哨兵按这几条标签给全市场打分，改完就重扫今天的推荐
  criteria: () =>
    request<{ items: CriterionItem[]; suggestions: CriterionSuggestion[] }>('/api/criteria'),
  updateCriterion: (
    id: number,
    payload: { value?: number; enabled?: boolean; op?: string },
  ) =>
    request<CriterionUpdateResult>(`/api/criteria/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  // 后台有没有扫描在跑：今天页据此提示「正在重新扫描」，跑完自己刷新
  sentinelScanStatus: () => request<SentinelScanStatus>('/api/sentinel/scan/status'),
  // 手动发起一次扫描（后台跑，不占请求）：同一时刻只跑一个，第二个自动排队
  sentinelScan: (market: 'A' | 'HK', limit = 50) =>
    request<{ ok: boolean; started: boolean; queued: boolean; message: string }>(
      `/api/sentinel/scan?market=${market}&limit=${limit}`,
      { method: 'POST' },
    ),
  // 今天的候选；不带日期就取库里的最新一次
  // mode=agent 智能体推荐（按像不像我买过的排）；mode=criteria 只看命中我口径的
  // offset：翻页 / 加载更多从第几条开始；total 让页面能画出「已显示 N / 共 M」
  sentinelCandidates: (market = 'A', limit = 20, mode = 'agent', offset = 0) =>
    request<{ items: SentinelCandidateItem[]; total: number }>(
      `/api/sentinel/candidates?market=${market}&limit=${limit}&mode=${mode}&offset=${offset}`,
    ),
  // 回音：上次推的票、我否掉的票，后来怎样了
  sentinelEcho: () => request<SentinelEchoSummary>('/api/sentinel/echo'),
  // 自定义筛选：某个市场能用的指标、运算符和默认条件
  screenerMetrics: (market: 'A' | 'HK') =>
    request<ScreenerMetrics>(`/api/screener/metrics?market=${market}`),
  // 在全市场面板上按条件筛：改条件立刻回。面板没拉好时后端回 ready=false
  screenerFilter: (payload: {
    market: 'A' | 'HK'
    conditions: ScreenerCondition[]
    logic?: 'and' | 'or'
    sort: string
    descending: boolean
    limit: number
    min_hits: number
  }) =>
    request<ScreenerFilterResult>('/api/screener/filter', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  // 市场榜单：按固定字段排序看全市场；面板没拉好同样回 ready=false
  screenerMovers: (payload: { market: 'A' | 'HK'; list: string; limit?: number }) =>
    request<ScreenerMoversResult>('/api/screener/movers', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  // 面板拉数进度：筛选接口说还没拉好时看它
  screenerPanel: (market: 'A' | 'HK') =>
    request<{ status: string; stage?: string; elapsed?: number; error?: string }>(
      `/api/screener/panel?market=${market}`,
    ),
  screenerPanelStart: (market: 'A' | 'HK', refresh = false) =>
    request<{ status: string; stage?: string; elapsed?: number; error?: string }>(
      `/api/screener/panel?market=${market}${refresh ? '&refresh=true' : ''}`,
      { method: 'POST' },
    ),
  // 每日筛选：规则清单与各规则各市场最新条数（今天页摘要用）
  dailyScreenOverview: () => request<DailyScreenOverview>('/api/daily-screen/overview'),
  // 每日筛选某条规则某市场的最新结果；默认前 20，limit=2000 展开全部
  dailyScreen: (rule: string, market: 'A' | 'HK', limit = 20, offset = 0) =>
    request<DailyScreenResponse>(
      `/api/daily-screen?rule=${encodeURIComponent(rule)}&market=${market}&limit=${limit}&offset=${offset}`,
    ),
  // 待办：所有还没处理的信号 + 盯的盘子多大。没信号时 items 是空数组
  signalsPending: () =>
    request<{ items: PendingSignal[]; watching: WatchingSummary }>('/api/signals/pending'),
  // 处理掉一条待办：这次不动（复用告警的已处理标记，不需要新表）
  alertHandled: (id: number, handled = true) =>
    request(`/api/alerts/${id}`, { method: 'PATCH', body: JSON.stringify({ handled }) }),
  // 我对一张卡的表态：research = 我去深研了，dismiss = 不感兴趣 + 一个事实理由
  sentinelFeedback: (payload: {
    market: string
    code: string
    action: 'dismiss' | 'research'
    reason?: string
    name?: string
    industry?: string
    price?: number | null
    scan_date?: string
    /** 我自己补的一句话：留进档案 */
    text?: string
    /** 当时那票的特征：记下来才知道我否的是一只什么样的票 */
    snapshot?: SentinelSnapshot
  }) =>
    request<SentinelFeedbackResult>('/api/sentinel/feedback', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  // 候选大多不在库里：按代码建档拿 id，不进自选
  openSecurity: (market: string, code: string, industry = '') =>
    request<OpenedSecurity>('/api/securities/open', {
      method: 'POST',
      body: JSON.stringify({ market, code, industry }),
    }),
  // 记忆：系统当前按什么在挑，加上我说过的每一句（接口仍带统计字段，页面只用规则与原话）
  preferencesProfile: () => request<PreferenceProfile>('/api/preferences/profile'),
  // 记忆文档：一份可点击编辑的文本；没保存过时返回按现有记忆拼出的初始内容
  memoryDocument: () => request<MemoryDocument>('/api/preferences/document'),
  updateMemoryDocument: (content: string) =>
    request<MemoryDocument>('/api/preferences/document', {
      method: 'PUT',
      body: JSON.stringify({ content }),
    }),
  // 立即整理记忆：把持仓、交易、自选等事实合并进文档
  refreshMemoryDocument: () =>
    request<MemoryRefreshResult>('/api/preferences/document/refresh', { method: 'POST' }),
  // 记忆历史版本：列表 / 全文 / 恢复
  memoryRevisions: () =>
    request<{ items: MemoryRevision[] }>('/api/preferences/document/revisions'),
  memoryRevision: (id: number) =>
    request<MemoryRevision>(`/api/preferences/document/revisions/${id}`),
  restoreMemoryRevision: (id: number) =>
    request<MemoryDocument & { restored: boolean }>(
      `/api/preferences/document/revisions/${id}/restore`,
      { method: 'POST' },
    ),
  // 记忆纠正确认卡点「确认写入」：写进「偏好与纠正」并留历史版本可回滚
  memoryCorrection: (payload: { quote: string; content: string; date: string }) =>
    request<MemoryDocument & { added?: boolean; section?: string }>(
      '/api/preferences/document/correction',
      { method: 'POST', body: JSON.stringify(payload) },
    ),
  // 停用或恢复一条我说过的话：留着，只是不再采用
  preferenceNoteActive: (id: number, active: boolean) =>
    request<PreferenceNote>(`/api/preferences/notes/${id}`, {
      method: 'PATCH',
      body: JSON.stringify({ active }),
    }),
  // 我的交易：只记事实，不给建议；account=sim 看训练场模拟成交
  trades: (limit = 200, account: 'real' | 'sim' = 'real') =>
    request<{ items: TradeItem[] }>(`/api/trades?limit=${limit}&account=${account}`),
  recordTrade: (payload: {
    market: string
    code: string
    side: 'buy' | 'add' | 'sell' | 'reduce' | 'hold' | 'note'
    trade_date: string
    price?: number | null
    shares?: number | null
    fee?: number | null
    reason?: string
    name?: string
    account?: 'real' | 'sim'
    reason_tag?: string
    horizon?: string
    invalidation?: string
  }) =>
    request<TradeItem>('/api/trades', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  // 只改 / 删手动记录的交易；导入的流水后端会拒
  updateTrade: (
    id: number,
    payload: {
      side: 'buy' | 'add' | 'sell' | 'reduce' | 'hold' | 'note'
      trade_date: string
      price?: number | null
      shares?: number | null
      fee?: number | null
      reason?: string
      reason_tag?: string
      horizon?: string
      invalidation?: string
    },
  ) =>
    request<TradeItem>(`/api/trades/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  deleteTrade: (id: number) =>
    request<{ ok: boolean }>(`/api/trades/${id}`, { method: 'DELETE' }),
  // 训练场：模拟账户 / 下单带价 / 小结 / 规则草案
  trainingAccount: () => request<SimAccount>('/api/training/account'),
  trainingAccountCreate: (initial_cash: number) =>
    request<SimAccount>('/api/training/account', {
      method: 'POST',
      body: JSON.stringify({ initial_cash }),
    }),
  trainingQuote: (market: string, code: string) =>
    request<TrainingQuote>(
      `/api/training/quote?market=${encodeURIComponent(market)}&code=${encodeURIComponent(code)}`,
    ),
  // 模拟委托：限价挂单，当日有效；列表接口会先按现价撮合
  trainingOrders: (limit = 100) =>
    request<{ items: SimOrder[] }>(`/api/training/orders?limit=${limit}`),
  trainingOrderCreate: (payload: {
    market: string
    code: string
    name?: string
    side: 'buy' | 'sell'
    price: number
    shares: number
    reason_tag?: string
    horizon?: string
    invalidation?: string
  }) =>
    request<SimOrder>('/api/training/orders', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  trainingOrderUpdate: (id: number, payload: { price?: number | null; shares?: number | null }) =>
    request<SimOrder>(`/api/training/orders/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  trainingOrderCancel: (id: number) =>
    request<SimOrder>(`/api/training/orders/${id}/cancel`, { method: 'POST' }),
  // 交易页 K 线：前复权日 / 周 / 月线，days=0 取上市以来全部（页面默认），取不到返回空 bars + error=true（不挡下单）
  trainingKline: (market: string, code: string, days = 0, period = 'day') =>
    request<KlineData>(
      `/api/training/kline?market=${encodeURIComponent(market)}&code=${encodeURIComponent(code)}&days=${days}&period=${encodeURIComponent(period)}`,
    ),
  // 交易页分时：当日 1 分钟价格 / 均价 / 成交量，取不到返回空 points + error=true（不挡下单）
  trainingMinute: (market: string, code: string) =>
    request<MinuteData>(
      `/api/training/minute?market=${encodeURIComponent(market)}&code=${encodeURIComponent(code)}`,
    ),
  trainingSummary: () => request<TrainingSummary>('/api/training/summary'),
  trainingRules: (source: 'sim' | 'real' = 'sim') =>
    request<TrainingRulesView>(`/api/training/rules?source=${source}`),
  trainingDraft: (source: 'sim' | 'real' = 'sim') =>
    request<TrainingRulesView>(`/api/training/rules/draft?source=${source}`, { method: 'POST' }),
  trainingAdopt: (id: number) =>
    request<TrainingRuleItem & { rescan?: { started: boolean; queued: boolean } }>(
      `/api/training/rules/${id}/adopt`,
      { method: 'POST' },
    ),
  trainingDismiss: (id: number) =>
    request<TrainingRuleItem>(`/api/training/rules/${id}/dismiss`, { method: 'POST' }),
  positions: () => request<{ items: PositionItem[] }>('/api/positions'),
  // 我的自选：带现价和估值分位（不依赖研报目标价）
  watchlist: () =>
    request<{ items: WatchlistItem[]; market_open?: boolean }>('/api/watchlist'),
  watchlistAdd: (payload: { security_id?: number; universe_id?: number; query?: string; thesis_note?: string }) =>
    request<WatchlistItem>('/api/watchlist', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  watchlistNote: (securityId: number, thesis_note: string) =>
    request<WatchlistItem>(`/api/watchlist/${securityId}`, {
      method: 'PATCH',
      body: JSON.stringify({ thesis_note }),
    }),
  watchlistRemove: (securityId: number) =>
    request<{ ok: boolean }>(`/api/watchlist/${securityId}`, { method: 'DELETE' }),
  // 价格提醒：到价提醒我，触发后进今天页
  triggers: () => request<TriggerListData>('/api/triggers'),
  triggerCreate: (payload: { security_id: number; direction: TriggerDirection; target_price: number; note?: string }) =>
    request<TriggerItem>('/api/triggers', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  triggerStatus: (id: number, status: TriggerStatus) =>
    request<TriggerItem>(`/api/triggers/${id}`, {
      method: 'PATCH',
      body: JSON.stringify({ status }),
    }),
  triggerDelete: (id: number) =>
    request<{ ok: boolean }>(`/api/triggers/${id}`, { method: 'DELETE' }),
  // 到价提醒处理过了：标已处理，从今天页待办消失
  triggerEventHandled: (id: number, handled = true) =>
    request(`/api/trigger-events/${id}`, {
      method: 'PATCH',
      body: JSON.stringify({ handled }),
    }),
  // 股票搜索：代码 / 名称 / 拼音首字母
  securitiesSearch: (q: string, limit = 8) =>
    request<{ items: SecuritySearchItem[]; ready: boolean }>(
      `/api/securities/search?q=${encodeURIComponent(q)}&limit=${limit}`,
    ),
  // 我的筛选方案：把当前条件存下来，下次一键用
  screenerPresets: () => request<{ items: ScreenerPreset[] }>('/api/screener/presets'),
  screenerPresetCreate: (payload: {
    name: string
    market: 'A' | 'HK'
    conditions: ScreenerCondition[]
    logic?: 'and' | 'or'
    sort?: string
    descending?: boolean
  }) =>
    request<ScreenerPreset>('/api/screener/presets', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  screenerPresetDelete: (id: number) =>
    request<{ ok: boolean }>(`/api/screener/presets/${id}`, { method: 'DELETE' }),
  // 行业：有哪些行业、每个行业的成分股（带面板指标）
  industries: (market: 'A' | 'HK') => request<IndustryCatalog>(`/api/industries?market=${market}`),
  industryCandidates: (market: 'A' | 'HK', level1: string, limit = 300) =>
    request<IndustryCandidates>(
      `/api/industries/candidates?market=${market}&level1=${encodeURIComponent(level1)}&limit=${limit}`,
    ),
  profile: () => request<ProfileView>('/api/profile'),
  // 券商流水：先预览再入库
  previewTrades: (file: File) => upload<TradeImportPreview>('/api/trades/import/preview', file),
  importTrades: (file: File) => upload<TradeImportResult>('/api/trades/import', file),
  // 机会邮件（第 3 批底座）：开关、脱敏状态与明确标注【测试】的验证邮件
  opportunityMail: () => request<OpportunityMailStatus>('/api/opportunity-mail'),
  updateOpportunityMail: (payload: { enabled: boolean }) =>
    request<OpportunityMailStatus & { ok: boolean }>('/api/opportunity-mail', {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  sendOpportunityMailTest: () =>
    request<OpportunityMailTestResult>('/api/opportunity-mail/test', { method: 'POST' }),
  settings: () => request<SettingsData>('/api/settings'),
  updateSettings: (payload: {
    research_model?: string
    research_effort?: string
    model_roles?: Record<string, { profile: string; model: string } | null>
    llm_runtime?: Partial<LlmRuntimeSettings>
  }) =>
    request<{
      ok: boolean
      research_model: string
      research_effort: string
      model_roles: ModelRoleConfig
      llm_runtime: LlmRuntimeSettings
    }>('/api/settings', {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  // 我的框架：只读版本快照（口径 / 纪律 / 研究标准 / 边界 + 近 90 天回看）
  framework: () => request<FrameworkData>('/api/framework'),
  // 近 90 天回看：复盘差距卡 + 熟悉度指标（只读、可复算）
  frameworkInsight: () => request<FrameworkInsight>('/api/framework/insight'),
  // 框架建议确认闭环：采纳走既有机制并升版；不要只记冷却 / 状态
  adoptSuggestion: (id: string) =>
    request<FrameworkData>(`/api/framework/suggestions/${encodeURIComponent(id)}/adopt`, {
      method: 'POST',
    }),
  dismissSuggestion: (id: string) =>
    request<FrameworkData>(`/api/framework/suggestions/${encodeURIComponent(id)}/dismiss`, {
      method: 'POST',
    }),
  // 助理回答下的「记进框架」：只存一条待确认候选，不改规则、不升版
  assistantCandidate: (messageId: number, text: string) =>
    request<FrameworkCandidate>(`/api/assistant/messages/${messageId}/candidate`, {
      method: 'POST',
      body: JSON.stringify({ text }),
    }),
  // 助理回答下的「记进记忆」：直接把一句话追加进记忆文档
  assistantMemory: (messageId: number, text: string) =>
    request<MemoryDocument & { added?: boolean }>(`/api/assistant/messages/${messageId}/memory`, {
      method: 'POST',
      body: JSON.stringify({ text }),
    }),
  // AI 投资助理：只读问答，对话存在本地库；聊天走 SSE 流式返回
  assistantConversations: () =>
    request<{ items: AssistantConversation[] }>('/api/assistant/conversations'),
  assistantConversation: (id: number) =>
    request<AssistantConversationDetail>(`/api/assistant/conversations/${id}`),
  assistantDeleteConversation: (id: number) =>
    request<{ ok: boolean }>(`/api/assistant/conversations/${id}`, { method: 'DELETE' }),
  assistantRenameConversation: (id: number, title: string) =>
    request<AssistantConversation>(`/api/assistant/conversations/${id}`, {
      method: 'PATCH',
      body: JSON.stringify({ title }),
    }),
  // AI 投资助理权限：你在权限申请卡上点「允许，长期有效」，按权限种类长期生效
  assistantGrantPermission: (permission: string) =>
    request<{ permission: string; label: string; granted: boolean; granted_at: string }>(
      '/api/assistant/permissions',
      { method: 'POST', body: JSON.stringify({ permission }) },
    ),
  assistantChat: (
    payload: {
      message: string
      conversation_id?: number
      security_id?: number
      focus_type?: 'today_item' | 'plan' | 'blocker'
      focus_id?: number
    },
    handlers: { onEvent: (event: AssistantEvent) => void; signal?: AbortSignal },
  ): Promise<void> =>
    streamAssistantRequest('/api/assistant/chat', payload, handlers, '发送失败'),
  assistantRegenerate: (
    messageId: number,
    handlers: { onEvent: (event: AssistantEvent) => void; signal?: AbortSignal },
  ): Promise<void> =>
    streamAssistantRequest(
      `/api/assistant/messages/${messageId}/regenerate`,
      null,
      handlers,
      '重新生成失败',
    ),
  // 标的补登记记录（只主人）：列表与批准 / 忽略 / 撤销，服务端校验主人角色
  securityRegistrationRequests: () =>
    request<{ items: SecurityRegistrationRecord[] }>(
      '/api/securities/registration-requests',
    ),
  securityRegistrationApprove: (id: number) =>
    request<SecurityRegistrationApproveResult>(
      `/api/securities/registration-requests/${id}/approve`,
      { method: 'POST' },
    ),
  securityRegistrationReject: (id: number) =>
    request<{ ok: boolean; record: SecurityRegistrationRecord }>(
      `/api/securities/registration-requests/${id}/reject`,
      { method: 'POST' },
    ),
  securityRegistrationRevoke: (id: number) =>
    request<SecurityRegistrationRevokeResult>(
      `/api/securities/registration-requests/${id}/revoke`,
      { method: 'POST' },
    ),
  // 公募 REIT「按假设算账」：假设方案增删改查、不保存的试算、508001 示例
  // 研究工作台（批 1/2 后端接口）：项目、步骤、资料与自动收集
  researchProjects: (securityId?: number) =>
    request<{ items: ResearchProject[]; total: number }>(
      '/api/research/projects' + (securityId != null ? `?security_id=${securityId}` : ''),
    ),
  researchEnterProject: (payload: {
    security_id?: number
    symbol?: string
    market?: string
    code?: string
    created_from?: 'manual' | 'deep_research' | 'import'
  }) =>
    request<ResearchProject>('/api/research/projects', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  researchProject: (projectId: number) =>
    request<ResearchProject>(`/api/research/projects/${projectId}`),
  researchSteps: (projectId: number) =>
    request<{ items: ResearchStep[]; total: number }>(`/api/research/projects/${projectId}/steps`),
  researchUpdateStep: (stepId: number, payload: { done?: boolean; question?: string }) =>
    request<ResearchStep>(`/api/research/steps/${stepId}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  researchMaterials: (projectId: number, category?: string) =>
    request<{ items: ResearchMaterial[]; total: number }>(
      `/api/research/projects/${projectId}/materials` +
        (category ? `?category=${encodeURIComponent(category)}` : ''),
    ),
  researchMaterial: (materialId: number) =>
    request<ResearchMaterial>(`/api/research/materials/${materialId}`),
  researchMaterialFileUrl: (materialId: number, download = false) =>
    `${BASE}/api/research/materials/${materialId}/file${download ? '?download=1' : ''}`,
  researchCollectStatus: (projectId: number) =>
    request<ResearchCollectStatus>(`/api/research/projects/${projectId}/collect/status`),
  researchStartCollect: (projectId: number) =>
    request<{ ok: boolean; message: string }>(`/api/research/projects/${projectId}/collect`, {
      method: 'POST',
    }),
  researchCancelCollect: (projectId: number) =>
    request<{ ok: boolean; message: string }>(`/api/research/projects/${projectId}/collect/cancel`, {
      method: 'POST',
    }),
  // 研究工作台（批 4）：笔记自动保存与历史、插入步骤表、要盯的事增删改
  researchNote: (projectId: number) =>
    request<ResearchNote>(`/api/research/projects/${projectId}/note`),
  researchSaveNote: (
    projectId: number,
    payload: { content?: string; summary?: string; source?: 'manual' | 'assistant' | 'import' | 'restore' },
  ) =>
    request<ResearchNote>(`/api/research/projects/${projectId}/note`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  researchNoteRevisions: (projectId: number) =>
    request<{ items: ResearchNoteRevision[]; total: number }>(
      `/api/research/projects/${projectId}/note/revisions`,
    ),
  researchNoteRevision: (projectId: number, version: number) =>
    request<ResearchNoteRevision>(
      `/api/research/projects/${projectId}/note/revisions/${version}`,
    ),
  researchStepsTable: (projectId: number) =>
    request<ResearchStepsTable>(`/api/research/projects/${projectId}/steps/table`),
  researchWatchItems: (projectId: number) =>
    request<{ items: ResearchWatchItem[]; total: number }>(
      `/api/research/projects/${projectId}/watch-items`,
    ),
  researchCreateWatchItem: (
    projectId: number,
    payload: { content: string; due_date?: string | null },
  ) =>
    request<ResearchWatchItem>(`/api/research/projects/${projectId}/watch-items`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  researchUpdateWatchItem: (
    itemId: number,
    payload: { content?: string; due_date?: string | null },
  ) =>
    request<ResearchWatchItem>(`/api/research/watch-items/${itemId}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  researchDeleteWatchItem: (itemId: number) =>
    request<{ ok: boolean; deleted_id: number }>(`/api/research/watch-items/${itemId}`, {
      method: 'DELETE',
    }),
  researchConvertWatchItem: (itemId: number) =>
    request<{
      ok: boolean
      created: boolean
      watch_item: ResearchWatchItem
      checkpoint: { id: number; security_id: number; text: string; status: string; due_at: string | null }
    }>(`/api/research/watch-items/${itemId}/convert`, {
      method: 'POST',
    }),
  reitValuationLoadExample: (name = '') =>
    request<ReitValuationProfile>('/api/reit-valuations/example/load', {
      method: 'POST',
      body: JSON.stringify({ name }),
    }),
  reitValuationProfiles: (securityId?: number) =>
    request<{ items: ReitValuationProfile[]; total: number }>(
      '/api/reit-valuations/profiles' + (securityId != null ? `?security_id=${securityId}` : ''),
    ),
  reitValuationCreateProfile: (payload: ReitValuationPayload) =>
    request<ReitValuationProfile>('/api/reit-valuations/profiles', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  reitValuationUpdateProfile: (id: number, payload: ReitValuationPayload) =>
    request<ReitValuationProfile>(`/api/reit-valuations/profiles/${id}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  reitValuationDeleteProfile: (id: number) =>
    request<{ ok: boolean; deleted_id: number }>(`/api/reit-valuations/profiles/${id}`, {
      method: 'DELETE',
    }),
  reitValuationCalculate: (payload: ReitValuationPayload) =>
    request<ReitValuationResult>('/api/reit-valuations/calculate', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
}

/** 助理 SSE 流式请求：chat 与重新生成共用解析；payload 为 null 时不带请求体。 */
async function streamAssistantRequest(
  url: string,
  payload: unknown,
  handlers: { onEvent: (event: AssistantEvent) => void; signal?: AbortSignal },
  fallbackError: string,
): Promise<void> {
  const response = await fetch(`${BASE}${url}`, {
    method: 'POST',
    headers: payload === null ? undefined : { 'Content-Type': 'application/json' },
    body: payload === null ? undefined : JSON.stringify(payload),
    signal: handlers.signal,
  })
  if (!response.ok) {
    const body = await response.json().catch(() => ({ detail: response.statusText }))
    if (response.status === 401) notifyUnauthorized(url)
    throw new ApiError(body.detail || fallbackError, response.status)
  }
  if (!response.body) throw new Error('当前浏览器不支持流式响应')
  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  const flush = (block: string) => {
    const data = block
      .split('\n')
      .filter((line) => line.startsWith('data:'))
      .map((line) => line.slice(5).trim())
      .join('\n')
    if (!data) return
    try {
      handlers.onEvent(JSON.parse(data) as AssistantEvent)
    } catch {
      // 单个坏块不拖垮整条流
    }
  }
  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    let split = buffer.search(/\r?\n\r?\n/)
    while (split !== -1) {
      const block = buffer.slice(0, split)
      buffer = buffer.slice(split).replace(/^\r?\n\r?\n/, '')
      flush(block)
      split = buffer.search(/\r?\n\r?\n/)
    }
  }
  buffer += decoder.decode()
  if (buffer.trim()) flush(buffer)
}
