import { useEffect, useId, useRef, useState, type FocusEvent, type MouseEvent } from 'react'
import { MenuOutlined } from '@ant-design/icons'

export interface OutlineChild {
  key: string
  label: string
}

export interface OutlineNode {
  key: string
  label: string
  target: string
  children?: OutlineChild[]
}

interface SecurityOutlineProps {
  nodes: OutlineNode[]
  activeChild?: string
  onPickChild?: (key: string) => void
  resetKey?: string
}

const SPY_LINE = 0.28
const SCROLL_OFFSET = 12

function prefersReducedMotion(): boolean {
  return window.matchMedia('(prefers-reduced-motion: reduce)').matches
}

/** 个股页节点索引：桌面是贴右圆点轨（悬停 / 键盘聚焦展开）；窄屏收成页头「目录」按钮 + 浮层。 */
export function SecurityOutline({ nodes, activeChild, onPickChild, resetKey }: SecurityOutlineProps) {
  const [active, setActive] = useState(nodes[0]?.key ?? '')
  const [open, setOpen] = useState(false)
  const [mobileOpen, setMobileOpen] = useState(false)
  const [top, setTop] = useState<number | null>(null)
  const navRef = useRef<HTMLElement | null>(null)
  const mobileRef = useRef<HTMLDivElement | null>(null)
  const hoveringRef = useRef(false)
  const nodesRef = useRef(nodes)
  nodesRef.current = nodes
  const popId = useId()
  const signature = nodes.map((node) => node.key + ':' + (node.children?.length ?? 0)).join('|')

  useEffect(() => {
    let raf = 0
    const compute = () => {
      raf = 0
      const list = nodesRef.current
      if (!list.length) return
      const line = window.innerHeight * SPY_LINE
      let current = list[0].key
      for (const node of list) {
        const el = document.querySelector(node.target)
        if (el && el.getBoundingClientRect().top <= line) current = node.key
      }
      const root = document.documentElement
      if (window.innerHeight + window.scrollY >= root.scrollHeight - 2) {
        current = list[list.length - 1].key
      }
      setActive(current)
    }
    const onScroll = () => {
      if (!raf) raf = requestAnimationFrame(compute)
    }
    compute()
    window.addEventListener('scroll', onScroll, { passive: true })
    window.addEventListener('resize', onScroll)
    return () => {
      window.removeEventListener('scroll', onScroll)
      window.removeEventListener('resize', onScroll)
      if (raf) cancelAnimationFrame(raf)
    }
  }, [signature, resetKey])

  useEffect(() => {
    if (!mobileOpen) return
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setMobileOpen(false)
    }
    const onPointerDown = (event: PointerEvent) => {
      const root = mobileRef.current
      if (root && event.target instanceof Node && root.contains(event.target)) return
      setMobileOpen(false)
    }
    document.addEventListener('keydown', onKeyDown)
    document.addEventListener('pointerdown', onPointerDown, true)
    return () => {
      document.removeEventListener('keydown', onKeyDown)
      document.removeEventListener('pointerdown', onPointerDown, true)
    }
  }, [mobileOpen])

  if (nodes.length < 2) return null

  // 展开时锁住轨道顶部，避免子项出现把圆点整体推走
  const show = () => {
    if (open) return
    const el = navRef.current
    if (el) setTop(Math.round(el.getBoundingClientRect().top))
    setOpen(true)
  }

  const handleMouseEnter = () => {
    hoveringRef.current = true
    show()
  }

  const handleMouseLeave = () => {
    hoveringRef.current = false
    const el = navRef.current
    if (el && el.contains(document.activeElement)) return
    setOpen(false)
  }

  const handleFocus = () => show()

  const handleBlur = (event: FocusEvent<HTMLElement>) => {
    const next = event.relatedTarget as Node | null
    if (next && event.currentTarget.contains(next)) return
    if (hoveringRef.current) return
    setOpen(false)
  }

  const scrollToSelector = (selector: string) => {
    const el = document.querySelector(selector)
    if (!el) return
    // 窄屏顶部栏是 sticky 的：滚动目标要让开它的高度，桌面顶部栏隐藏时高度为 0
    const bar = document.querySelector('.mobile-topbar') as HTMLElement | null
    const barHeight = bar && bar.getClientRects().length ? bar.getBoundingClientRect().height : 0
    const topEdge = window.scrollY + el.getBoundingClientRect().top - SCROLL_OFFSET - barHeight
    window.scrollTo({
      top: Math.max(0, topEdge),
      behavior: prefersReducedMotion() ? 'auto' : 'smooth',
    })
  }

  const pick = (event: MouseEvent<HTMLButtonElement>, target: string, childKey?: string) => {
    if (event.detail > 0) event.currentTarget.blur()
    if (childKey) {
      onPickChild?.(childKey)
      requestAnimationFrame(() => scrollToSelector(target))
      return
    }
    scrollToSelector(target)
  }

  const pickMobile = (event: MouseEvent<HTMLButtonElement>, target: string, childKey?: string) => {
    setMobileOpen(false)
    pick(event, target, childKey)
  }

  const toTop = (event: MouseEvent<HTMLButtonElement>) => {
    if (event.detail > 0) event.currentTarget.blur()
    window.scrollTo({ top: 0, behavior: prefersReducedMotion() ? 'auto' : 'smooth' })
  }

  return (
    <>
      <div className="security-outline-mobile" ref={mobileRef}>
        <button
          type="button"
          className="security-outline-toggle"
          aria-expanded={mobileOpen}
          aria-controls={popId}
          onClick={() => setMobileOpen((value) => !value)}
        >
          <MenuOutlined aria-hidden="true" />
          <span>目录</span>
        </button>
        {mobileOpen ? (
          <div className="security-outline-pop" id={popId} role="dialog" aria-label="页面索引">
            <div className="security-outline-pop-title">页面索引</div>
            {nodes.map((node) => (
              <div className="security-outline-group" key={node.key}>
                <button
                  type="button"
                  className={'security-outline-row' + (active === node.key ? ' active' : '')}
                  aria-current={active === node.key ? 'location' : undefined}
                  onClick={(event) => pickMobile(event, node.target)}
                >
                  <span className="security-outline-label">{node.label}</span>
                  <span className="security-outline-mark" aria-hidden="true" />
                </button>
                {node.children ? (
                  <div className="security-outline-subs">
                    {node.children.map((child) => {
                      const childActive = active === node.key && activeChild === child.key
                      return (
                        <button
                          type="button"
                          key={child.key}
                          className={'security-outline-sub' + (childActive ? ' active' : '')}
                          aria-current={childActive ? 'location' : undefined}
                          onClick={(event) => pickMobile(event, node.target, child.key)}
                        >
                          {child.label}
                        </button>
                      )
                    })}
                  </div>
                ) : null}
              </div>
            ))}
            <div className="security-outline-foot">
              <button
                type="button"
                className="security-outline-top"
                onClick={(event) => {
                  setMobileOpen(false)
                  toTop(event)
                }}
              >
                回到顶部
              </button>
            </div>
          </div>
        ) : null}
      </div>
      <nav
        ref={navRef}
        className={'security-outline' + (open ? ' open' : '')}
        style={open && top != null ? { top } : undefined}
        aria-label="页面索引"
        onMouseEnter={handleMouseEnter}
        onMouseLeave={handleMouseLeave}
        onFocus={handleFocus}
        onBlur={handleBlur}
      >
        {nodes.map((node) => (
          <div className="security-outline-group" key={node.key}>
            <button
              type="button"
              className={'security-outline-row' + (active === node.key ? ' active' : '')}
              aria-current={active === node.key ? 'location' : undefined}
              onClick={(event) => pick(event, node.target)}
            >
              <span className="security-outline-label">{node.label}</span>
              <span className="security-outline-mark" aria-hidden="true" />
            </button>
            {node.children ? (
              <div className="security-outline-subs">
                {node.children.map((child) => {
                  const childActive = active === node.key && activeChild === child.key
                  return (
                    <button
                      type="button"
                      key={child.key}
                      className={'security-outline-sub' + (childActive ? ' active' : '')}
                      aria-current={childActive ? 'location' : undefined}
                      onClick={(event) => pick(event, node.target, child.key)}
                    >
                      {child.label}
                    </button>
                  )
                })}
              </div>
            ) : null}
          </div>
        ))}
        <div className="security-outline-foot">
          <button type="button" className="security-outline-top" onClick={toTop}>回到顶部</button>
        </div>
      </nav>
    </>
  )
}
