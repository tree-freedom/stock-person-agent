import { useCallback, useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Pagination, Select, Skeleton, message } from 'antd'
import { api } from '../api'
import { alertHeadline, dateTime, normalizePct } from '../format'
import type { AlertItem, NoticeSecurityOption } from '../types'
import { AlertTag } from '../components/Common'

/** 自选资讯一页 20 条。 */
const PAGE_SIZE = 20
const ALL_SECURITIES = 0

function NoticeRow({ item, onOpen }: { item: AlertItem; onOpen: (securityId: number) => void }) {
  const fact = normalizePct(alertHeadline(item.title)).trim()
  return (
    <div className="todo-card todo-alert notice-row">
      <div className="todo-alert-main">
        <strong title={item.security_name}>{item.security_name}</strong>
        <span className="todo-symbol">{item.security_symbol}</span>
        <AlertTag value={item.level} />
        {item.source_url ? (
          <a
            className="todo-alert-title todo-notice-link"
            href={item.source_url}
            target="_blank"
            rel="noreferrer"
            title={fact}
          >
            {fact}
          </a>
        ) : (
          <span className="todo-alert-title" title={fact}>{fact}</span>
        )}
      </div>
      <div className="todo-acts">
        <span className="notice-date">{dateTime(item.created_at)}</span>
        <button type="button" className="todo-act ghost" onClick={() => onOpen(item.security_id)}>
          看个股
        </button>
      </div>
    </div>
  )
}

/**
 * 自选资讯：自选监控产生的全部公告，按时间倒序分页浏览，可按公司筛选。
 *
 * 它是公告全集，不参与待办计数，也不要求「标已处理」；重要的公告同时会进今天页待办。
 */
export default function NoticesPage() {
  const navigate = useNavigate()
  const [items, setItems] = useState<AlertItem[]>([])
  const [total, setTotal] = useState(0)
  const [importantTotal, setImportantTotal] = useState(0)
  const [securityCount, setSecurityCount] = useState(0)
  const [securities, setSecurities] = useState<NoticeSecurityOption[]>([])
  const [securityId, setSecurityId] = useState<number | null>(null)
  const [page, setPage] = useState(1)
  const [loading, setLoading] = useState(true)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const body = await api.notices(page, PAGE_SIZE, securityId)
      const pages = Math.max(1, Math.ceil(body.total / PAGE_SIZE))
      if (page > pages) {
        setPage(pages)
        return
      }
      setItems(body.items)
      setTotal(body.total)
      setImportantTotal(body.important_total)
      setSecurityCount(body.security_count)
      setSecurities(body.securities)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '加载失败')
    } finally {
      setLoading(false)
    }
  }, [page, securityId])

  useEffect(() => { void load() }, [load])

  const pickSecurity = (value: number) => {
    setSecurityId(value === ALL_SECURITIES ? null : value)
    setPage(1)
  }

  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE))
  const options = [
    { value: ALL_SECURITIES, label: `全部公司（${securities.length}）` },
    ...securities.map((item) => ({
      value: item.security_id,
      label: `${item.security_name} · ${item.security_symbol}（${item.notice_count}）`,
    })),
  ]

  return (
    <div className="today-page notices-page">
      <div className="today-head">
        <div className="today-title">
          <strong>自选资讯</strong>
          <span className="today-count">{total} 条</span>
        </div>
        {securities.length ? (
          <div className="today-acts">
            <Select
              className="notices-filter"
              value={securityId ?? ALL_SECURITIES}
              options={options}
              showSearch
              optionFilterProp="label"
              popupMatchSelectWidth={false}
              onChange={(value) => pickSecurity(Number(value))}
            />
          </div>
        ) : null}
      </div>
      <div className="today-main notices-main">
        {loading ? (
          <div className="notices-loading">
            <Skeleton active paragraph={{ rows: 6 }} />
          </div>
        ) : total ? (
          <>
            <div className="todo-group-head">
              <span>
                覆盖 <b>{securityCount}</b> 只 · 重要 <b>{importantTotal}</b> 条
              </span>
              {pages > 1 ? (
                <Pagination
                  simple
                  size="small"
                  current={page}
                  pageSize={PAGE_SIZE}
                  total={total}
                  showSizeChanger={false}
                  onChange={setPage}
                />
              ) : null}
            </div>
            {items.map((item) => (
              <NoticeRow key={item.id} item={item} onOpen={(id) => navigate('/security/' + id)} />
            ))}
          </>
        ) : (
          <div className="today-clear">
            {securityId == null ? '还没有自选公告' : '这家公司还没有公告'}
          </div>
        )}
      </div>
    </div>
  )
}
