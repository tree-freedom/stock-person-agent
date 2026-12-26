import { Navigate, Route, Routes, useLocation, useNavigate } from 'react-router-dom'
import TodoPage from './pages/TodoPage'
import ActivityPage from './pages/ActivityPage'
import NoticesPage from './pages/NoticesPage'
import SentinelTodayPage from './pages/SentinelTodayPage'
import MyPage from './pages/MyPage'
import ReviewPage from './pages/ReviewPage'
import SettingsPage from './pages/SettingsPage'
import SecurityPage from './pages/SecurityPage'
import SimAccountView from './components/SimAccountView'
import AssistantDrawer from './components/AssistantDrawer'
import LoginPage from './pages/LoginPage'
import { useAuth } from './auth'

/** 六个入口：今天看要处理的事，自选资讯看全部公告，找股去挑票，交易看自选/K线做模拟，我的管自己的东西，复盘每周回来看一眼。 */
const NAV = [
  {
    label: '今天',
    value: '/',
    icon: (
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <rect x="3.5" y="5" width="17" height="15.5" rx="2.5" />
        <path d="M8 3v4M16 3v4M3.5 10h17" />
      </svg>
    ),
  },
  {
    label: '自选资讯',
    value: '/notices',
    icon: (
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <rect x="4" y="5" width="16" height="14" rx="2" />
        <path d="M8 9h8M8 13h8M8 17h5" />
      </svg>
    ),
  },
  {
    label: '找股',
    value: '/discover',
    icon: (
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <circle cx="11" cy="11" r="6.5" />
        <path d="m15.8 15.8 4.7 4.7" />
      </svg>
    ),
  },
  {
    label: '交易',
    value: '/trade',
    icon: (
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <path d="M7 5v3M7 16v3M5 8h4v8H5zM17 4v3M17 15v4M15 7h4v8h-4z" />
      </svg>
    ),
  },
  {
    label: '我的',
    value: '/me',
    icon: (
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <path d="M4 8.5h16v11H4z" />
        <path d="M4 8.5 6 5h12l2 3.5" />
        <path d="M15 14h5" />
      </svg>
    ),
  },
  {
    label: '复盘',
    value: '/review',
    icon: (
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <path d="M5 4.5h10.5A3.5 3.5 0 0 1 19 8v11.5H8.5A3.5 3.5 0 0 1 5 16z" />
        <path d="M5 16a3.5 3.5 0 0 1 3.5-3.5H19" />
      </svg>
    ),
  },
]

/** 活动：智能体在做什么、产出与我的反馈，仅站长可见。 */
const ACTIVITY_NAV = {
  label: '活动',
  value: '/activity',
  icon: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M3 12h4l2.5-6 4 12 2.5-6h5" />
    </svg>
  ),
}

/**
 * 桌面工作台：左侧 64px 导航栏（品牌标 + 竖排页签 + 设置），内容区按页面各自排。
 * 个股页和设置页各有自己的「返回」，内容区仍保留侧栏方便切换。
 * 旧地址（/research、/monitor、/tasks、/dashboard…）一律跳回今天，书签和通知里的链接不会失效。
 */
export default function App() {
  const navigate = useNavigate()
  const location = useLocation()
  const { me, loading, isGuest, logout } = useAuth()
  const onSettings = location.pathname === '/settings'
  const active = location.pathname.startsWith('/notices')
    ? '/notices'
    : location.pathname.startsWith('/discover')
      ? '/discover'
    : location.pathname.startsWith('/trade')
      ? '/trade'
      : location.pathname.startsWith('/me')
        ? '/me'
        : location.pathname.startsWith('/review')
          ? '/review'
          : location.pathname.startsWith('/activity')
            ? '/activity'
            : location.pathname === '/'
            ? '/'
            : null

  if (loading) {
    return (
      <div className="auth-splash">
        <span className="rail-mark">A</span>
      </div>
    )
  }
  if (!me?.authenticated) return <LoginPage />
  const quota = me.guest

  return (
    <div className={'app-shell' + (isGuest ? ' is-guest' : '')}>
      <aside className="rail">
        <button type="button" className="rail-brand" title="AlphaDesk · 投研终端" aria-label="AlphaDesk 投研终端，返回今天" onClick={() => navigate('/')}>
          <span className="rail-mark">A</span>
          <span className="rail-brand-text">
            <span className="rail-name">AlphaDesk</span>
            <span className="rail-sub">投研终端</span>
          </span>
        </button>
        <nav className="rail-nav" aria-label="主导航">
          {[...NAV, ...(isGuest ? [] : [ACTIVITY_NAV])].map((item) => (
            <button
              key={item.value}
              type="button"
              className={'rail-item' + (item.label.length > 2 ? ' rail-item--wide' : '') + (active === item.value ? ' on' : '')}
              aria-current={active === item.value ? 'page' : undefined}
              onClick={() => navigate(item.value)}
            >
              {item.icon}
              <span>{item.label}</span>
            </button>
          ))}
        </nav>
        {!isGuest ? (
          <div className="rail-foot">
            <button
              type="button"
              className={'rail-item' + (onSettings ? ' on' : '')}
              aria-current={onSettings ? 'page' : undefined}
              onClick={() => navigate('/settings')}
            >
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M4 7h9M17 7h3M4 17h3M11 17h9" />
                <circle cx="15" cy="7" r="2" />
                <circle cx="9" cy="17" r="2" />
              </svg>
              <span>设置</span>
            </button>
          </div>
        ) : null}
      </aside>
      <main className="app-content">
        {isGuest ? (
          <div className="guest-bar">
            <span className="guest-bar-tag">访客</span>
            <span className="guest-bar-text">只读示例数据</span>
            {quota ? (
              <span className="guest-bar-quota">
                AI 助理今日剩余 <b>{quota.remaining}</b> / {quota.daily_limit} 次
              </span>
            ) : null}
            <button type="button" className="guest-bar-exit" onClick={() => void logout()}>
              退出访客
            </button>
          </div>
        ) : null}
        <Routes>
          <Route path="/" element={<TodoPage />} />
          <Route path="/notices" element={<NoticesPage />} />
          <Route path="/discover" element={<SentinelTodayPage />} />
          <Route path="/trade" element={<SimAccountView />} />
          <Route path="/me" element={<MyPage />} />
          <Route path="/review" element={<ReviewPage />} />
          <Route path="/activity" element={<ActivityPage />} />
          <Route path="/security/:id" element={<SecurityPage />} />
          <Route path="/settings" element={<SettingsPage />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </main>
      <AssistantDrawer />
    </div>
  )
}
