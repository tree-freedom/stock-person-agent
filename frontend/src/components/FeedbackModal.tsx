import { useEffect, useState } from 'react'
import { Input, Modal, Radio, message } from 'antd'

export interface FeedbackReasonOption {
  label: string
  value: string
}

interface Props {
  open: boolean
  title: string
  reasons: FeedbackReasonOption[]
  placeholder?: string
  okText?: string
  onClose: () => void
  onSubmit: (reason: string, text: string) => Promise<void>
}

/**
 * 不用了：选一个理由、写一句话，或者什么都不选直接收起。
 * 原因和原话都选填，不拦着用户一键关掉；写下的东西会进反馈记录。
 */
export default function FeedbackModal({
  open,
  title,
  reasons,
  placeholder = '选填：说一句原因或想法',
  okText = '不用了',
  onClose,
  onSubmit,
}: Props) {
  const [reason, setReason] = useState('')
  const [text, setText] = useState('')
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    if (open) {
      setReason('')
      setText('')
    }
  }, [open])

  const submit = async () => {
    setSaving(true)
    try {
      await onSubmit(reason, text.trim())
      onClose()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '操作失败')
    } finally {
      setSaving(false)
    }
  }

  return (
    <Modal
      open={open}
      title={title}
      onCancel={onClose}
      onOk={() => void submit()}
      okText={okText}
      cancelText="算了"
      confirmLoading={saving}
      destroyOnHidden
    >
      {reasons.length ? (
        <Radio.Group
          className="correction-reasons"
          value={reason || undefined}
          onChange={(event) => setReason(String(event.target.value ?? ''))}
        >
          {reasons.map((item) => (
            <Radio.Button key={item.value} value={item.value}>
              {item.label}
            </Radio.Button>
          ))}
        </Radio.Group>
      ) : null}
      <Input.TextArea
        className="correction-text"
        rows={3}
        maxLength={120}
        value={text}
        onChange={(event) => setText(event.target.value)}
        placeholder={placeholder}
      />
    </Modal>
  )
}
