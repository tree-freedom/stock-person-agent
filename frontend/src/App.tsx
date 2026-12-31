import { Navigate, Route, Routes, useLocation, useNavigate } from 'react-router-dom'
import TodoPage from './pages/TodoPage'
import ActivityPage from './pages/ActivityPage'
import NoticesPage from './pages/NoticesPage'
import SentinelTodayPage from './pages/SentinelTodayPage'
import MyPage from './pages/MyPage'
import ReviewPage from './pages/ReviewPage'
import SettingsPage from './pages/SettingsPage'
import SecurityPage from './pages/SecurityPage'
import AdminUsersPage from './pages/AdminUsersPage'
import StudyListPage from './pages/StudyListPage'
import StudyProjectPage from './pages/StudyProjectPage'
import SimAccountView from './components/SimAccountView'
import AssistantDrawer from './components/AssistantDrawer'
import MobileNav from './components/MobileNav'
import LoginPage from './pages/LoginPage'
import { isOwner, useAuth } from './auth'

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
  {
    label: '研究',
    value: '/study',
    icon: (
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <path d="M4.5 5.5A2.5 2.5 0 0 1 7 3h12.5v15.5H7a2.5 2.5 0 0 0-2.5 2.5z" />
        <path d="M4.5 5.5V21M8.5 7.5h7M8.5 11h7" />
      </svg>
    ),
  },
]

/** 活动：智能体在做什么、产出与我的反馈。 */
const ACTIVITY_NAV = {
  label: '活动',
  value: '/activity',
  icon: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M3 12h4l2.5-6 4 12 2.5-6h5" />
    </svg>
  ),
}

/** 账号管理：仅主人可见。 */
const ADMIN_NAV = {
  label: '账号',
  value: '/admin/users',
  icon: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <circle cx="9" cy="8" r="3" />
      <path d="M3.5 19c.7-3 2.8-4.5 5.5-4.5s4.8 1.5 5.5 4.5" />
      <path d="M16 5.5a3 3 0 0 1 0 5.5M17.5 14.8c1.8.6 3 2 3.5 4.2" />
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
  const { me, loading } = useAuth()
  const onSettings = location.pathname === '/settings'
  const onAdmin = location.pathname.startsWith('/admin')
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
          : location.pathname.startsWith('/study')
            ? '/study'
          : location.pathname.startsWith('/activity')
            ? '/activity'
            : onAdmin
              ? '/admin/users'
              : location.pathname === '/'
                ? '/'
                : null

  const allNav = isOwner(me) ? [...NAV, ACTIVITY_NAV, ADMIN_NAV] : [...NAV, ACTIVITY_NAV]
  const currentLabel = onSettings
    ? '设置'
    : onAdmin
      ? '账号'
      : location.pathname.startsWith('/security/')
        ? '个股详情'
        : location.pathname.startsWith('/study/')
          ? '研究项目'
        : allNav.find((item) => item.value === active)?.label ?? '今天'

  if (loading) {
    return (
      <div className="auth-splash">
        <span className="rail-mark">S</span>
      </div>
    )
  }
  if (!me?.authenticated) return <LoginPage />

  return (
    <div className="app-shell">
      <MobileNav items={allNav} active={active} onSettings={onSettings} pageTitle={currentLabel} />
      <aside className="rail">
        <button type="button" className="rail-brand" title="stock-person-agent · 投研终端" aria-label="stock-person-agent 投研终端，返回今天" onClick={() => navigate('/')}>
          <span className="rail-mark">S</span>
          <span className="rail-brand-text">
            <span className="rail-name">stock-person-agent</span>
            <span className="rail-sub">投研终端</span>
          </span>
        </button>
        <nav className="rail-nav" aria-label="主导航">
          {allNav.map((item) => (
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
      </aside>
      <main className="app-content">
        <Routes>
          <Route path="/" element={<TodoPage />} />
          <Route path="/notices" element={<NoticesPage />} />
          <Route path="/discover" element={<SentinelTodayPage />} />
          <Route path="/trade" element={<SimAccountView />} />
          <Route path="/me" element={<MyPage />} />
          <Route path="/review" element={<ReviewPage />} />
          <Route path="/activity" element={<ActivityPage />} />
          <Route path="/study" element={<StudyListPage />} />
          <Route path="/study/:securityId" element={<StudyProjectPage />} />
          <Route path="/security/:id" element={<SecurityPage />} />
          <Route path="/settings" element={<SettingsPage />} />
          <Route path="/admin/users" element={<AdminUsersPage />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
        <footer className="app-disclaimer" role="note">
          本工具仅用于研究与教育，不构成投资建议，不提供证券投资咨询或代客理财服务，不自动下单。
        </footer>
      </main>
      <AssistantDrawer />
    </div>
  )
}
