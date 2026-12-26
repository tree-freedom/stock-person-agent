import { useEffect, useRef, useState, type FocusEvent, type MouseEvent } from 'react'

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

/** 个股页右侧节点索引：收起是贴右圆点轨，鼠标移入 / 键盘聚焦展开节点列表，点击滚动到区块。 */
export function SecurityOutline({ nodes, activeChild, onPickChild, resetKey }: SecurityOutlineProps) {
  const [active, setActive] = useState(nodes[0]?.key ?? '')
  const [open, setOpen] = useState(false)
  const [top, setTop] = useState<number | null>(null)
  const navRef = useRef<HTMLElement | null>(null)
  const hoveringRef = useRef(false)
  const nodesRef = useRef(nodes)
  nodesRef.current = nodes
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
    const topEdge = window.scrollY + el.getBoundingClientRect().top - SCROLL_OFFSET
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

  const toTop = (event: MouseEvent<HTMLButtonElement>) => {
    if (event.detail > 0) event.currentTarget.blur()
    window.scrollTo({ top: 0, behavior: prefersReducedMotion() ? 'auto' : 'smooth' })
  }

  return (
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
  )
}
