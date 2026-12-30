import { useEffect, useState } from 'react'
import type { ReactNode } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'

export interface MobileNavItem {
  label: string
  value: string
  icon: ReactNode
}

interface Props {
  items: MobileNavItem[]
  active: string | null
  onSettings: boolean
  pageTitle: string
}

/**
 * 窄屏外壳：顶部栏（品牌 + 当前页 + 菜单按钮）加左侧抽屉。
 * 桌面 ≥1080 时整块由 CSS 隐藏，仍用原来的 64px 左侧 rail。
 */
export default function MobileNav({ items, active, onSettings, pageTitle }: Props) {
  const navigate = useNavigate()
  const location = useLocation()
  const [open, setOpen] = useState(false)

  useEffect(() => {
    setOpen(false)
  }, [location.pathname])

  useEffect(() => {
    if (!open) return
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false)
    }
    document.addEventListener('keydown', onKeyDown)
    const previous = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    return () => {
      document.removeEventListener('keydown', onKeyDown)
      document.body.style.overflow = previous
    }
  }, [open])

  const go = (value: string) => {
    setOpen(false)
    navigate(value)
  }

  return (
    <>
      <header className="mobile-topbar">
        <button
          type="button"
          className="mobile-brand"
          aria-label="stock-person-agent 投研终端，返回今天"
          onClick={() => go('/')}
        >
          <span className="rail-mark">S</span>
          <span className="mobile-brand-text">
            <span className="mobile-brand-name">stock-person-agent</span>
            <span className="mobile-brand-page">{pageTitle}</span>
          </span>
        </button>
        <button
          type="button"
          className="mobile-menu-btn"
          aria-label="打开导航菜单"
          aria-expanded={open}
          aria-controls="mobile-nav-drawer"
          onClick={() => setOpen(true)}
        >
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" aria-hidden="true">
            <path d="M4 7h16M4 12h16M4 17h16" />
          </svg>
        </button>
      </header>
      {open ? (
        <div className="mobile-nav-layer">
          <div className="mobile-nav-backdrop" aria-hidden="true" onClick={() => setOpen(false)} />
          <aside
            id="mobile-nav-drawer"
            className="mobile-nav-drawer"
            role="dialog"
            aria-modal="true"
            aria-label="主导航"
          >
            <div className="mobile-nav-head">
              <span className="rail-mark">S</span>
              <span className="mobile-nav-head-text">
                <span className="mobile-nav-brand-name">stock-person-agent</span>
                <span className="mobile-nav-brand-sub">投研终端</span>
              </span>
              <button
                type="button"
                className="mobile-nav-close"
                aria-label="关闭导航菜单"
                onClick={() => setOpen(false)}
              >
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" aria-hidden="true">
                  <path d="M6 6l12 12M18 6L6 18" />
                </svg>
              </button>
            </div>
            <nav className="mobile-nav-list" aria-label="主导航">
              {items.map((item) => (
                <button
                  key={item.value}
                  type="button"
                  className={'mobile-nav-item' + (active === item.value ? ' on' : '')}
                  aria-current={active === item.value ? 'page' : undefined}
                  onClick={() => go(item.value)}
                >
                  {item.icon}
                  <span>{item.label}</span>
                </button>
              ))}
            </nav>
            <div className="mobile-nav-foot">
              <button
                type="button"
                className={'mobile-nav-item' + (onSettings ? ' on' : '')}
                aria-current={onSettings ? 'page' : undefined}
                onClick={() => go('/settings')}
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
        </div>
      ) : null}
    </>
  )
}
