import { useEffect, useState } from 'react'
import { Form, Input, InputNumber, Modal, Segmented, message } from 'antd'
import { api } from '../api'
import type { SecuritySearchItem, TriggerDirection } from '../types'

type Picked = { id: number; market: string; code: string; name: string }

/** 设提醒：到多少钱叫我。到了进「今天」的待办，也会推飞书。 */
export default function TriggerModal({
  open,
  security,
  onClose,
  onSaved,
}: {
  open: boolean
  /** 从个股页进来时固定这一只；从「我的→提醒」新建时不传，先在弹窗里搜。 */
  security?: Picked | null
  onClose: () => void
  onSaved: () => void
}) {
  const [form] = Form.useForm<{ direction: TriggerDirection; target_price: number; note?: string }>()
  const [picked, setPicked] = useState<Picked | null>(null)
  const [keyword, setKeyword] = useState('')
  const [hits, setHits] = useState<SecuritySearchItem[]>([])
  const [searching, setSearching] = useState(false)
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    if (!open) return
    setPicked(security ?? null)
    setKeyword('')
    setHits([])
    form.setFieldsValue({ direction: 'at_or_below' })
    // 只在打开的那一刻初始化；弹窗开着时外面重渲染不该把我在填的数冲掉（依赖故意只写 [open]）
  }, [open])

  const search = async (value: string) => {
    const q = value.trim()
    if (!q) {
      setHits([])
      return
    }
    setSearching(true)
    try {
      const body = await api.securitiesSearch(q, 8)
      setHits(body.items)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '搜索失败')
    } finally {
      setSearching(false)
    }
  }

  const pick = async (item: SecuritySearchItem) => {
    try {
      const opened = await api.openSecurity(item.market, item.code, item.industry ?? '')
      setPicked({ id: opened.id, market: opened.market, code: opened.code, name: opened.name })
      setHits([])
      setKeyword('')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '打不开这只票')
    }
  }

  const submit = async () => {
    if (!picked) {
      message.warning('先选一只股票')
      return
    }
    const values = await form.validateFields().catch(() => null)
    if (!values) return
    setSaving(true)
    try {
      await api.triggerCreate({
        security_id: picked.id,
        direction: values.direction,
        target_price: values.target_price,
        note: values.note ?? '',
      })
      message.success('提醒设好了')
      onSaved()
      onClose()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '设提醒失败')
    } finally {
      setSaving(false)
    }
  }

  return (
    <Modal
      open={open}
      title={picked ? `设提醒 · ${picked.name}` : '设提醒'}
      onCancel={onClose}
      onOk={() => void submit()}
      okText="设好了"
      cancelText="取消"
      confirmLoading={saving}
      destroyOnHidden
    >
      {!security && !picked ? (
        <div className="pick-box">
          <Input.Search
            value={keyword}
            onChange={(event) => setKeyword(event.target.value)}
            onSearch={(value) => void search(value)}
            placeholder="代码或名称"
            loading={searching}
            allowClear
          />
          {hits.length ? (
            <div className="pick-list">
              {hits.map((item) => (
                <button
                  type="button"
                  key={`${item.market}:${item.code}`}
                  className="pick-row"
                  onClick={() => void pick(item)}
                >
                  <strong>{item.name}</strong>
                  <span>{item.code}{item.market === 'HK' ? ' · 港股' : ''}</span>
                </button>
              ))}
            </div>
          ) : null}
        </div>
      ) : null}
      {picked ? (
        <Form form={form} layout="vertical" size="small">
          <Form.Item name="direction" label="到价提醒我">
            <Segmented
              block
              options={[
                { label: '≤ 这个价买', value: 'at_or_below' },
                { label: '≥ 这个价卖', value: 'at_or_above' },
              ]}
            />
          </Form.Item>
          <Form.Item name="target_price" label="价格" rules={[{ required: true, message: '填一个价格' }]}>
            <InputNumber style={{ width: '100%' }} min={0} precision={3} placeholder="目标价" />
          </Form.Item>
          <Form.Item name="note" label="备注">
            <Input maxLength={120} placeholder="一句话，例如「到我的买点」" />
          </Form.Item>
        </Form>
      ) : null}
    </Modal>
  )
}
