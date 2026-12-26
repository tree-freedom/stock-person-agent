import { useEffect, useState } from 'react'
import { Input, Modal, Radio, message } from 'antd'

/** 不对的理由：只放事实，不放看好看空——那是我自己的判断，不该喂回去。 */
export const REASONS = [
  { label: '行业不想碰', value: 'sector' },
  { label: '太小不好动手', value: 'small' },
  { label: '已经看过', value: 'seen' },
  { label: '看不懂', value: 'unclear' },
]

/** 这个理由实际会发生什么：照实说，不吹「都生效」。 */
export const REASON_EFFECT: Record<string, string> = {
  sector: '这个行业我往后排了，这只 30 天不再出现',
  small: '这只 30 天不再出现，攒够 3 次会建议改流动性那条',
  seen: '这只 30 天不再出现',
  unclear: '这只 30 天不再出现，还没变成规则',
  other: '这只 30 天不再出现，你那句话我记着',
}

interface Props {
  open: boolean
  title: string
  onClose: () => void
  onSubmit: (reason: string, text: string) => Promise<void>
}

/**
 * 不对：说一句话或选一个理由。
 * 理由会真的改变今天的名单；写的那句会记进档案——留着，不删。
 */
export default function CorrectionModal({
  open,
  title,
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
    if (!reason && !text.trim()) {
      message.error('说一句话或者选个理由')
      return
    }
    setSaving(true)
    try {
      await onSubmit(reason, text.trim())
      onClose()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '记不下')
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
      okText="记下"
      cancelText="算了"
      confirmLoading={saving}
      destroyOnHidden
    >
      {/* 用 Radio.Group 而不是 Segmented：Segmented 没有值时会默认选中第一项，
          用户只想写一句话，也会被记成「行业不想碰」。 */}
      <Radio.Group
        className="correction-reasons"
        value={reason || undefined}
        onChange={(event) => setReason(String(event.target.value ?? ''))}
      >
        {REASONS.map((item) => (
          <Radio.Button key={item.value} value={item.value}>
            {item.label}
          </Radio.Button>
        ))}
      </Radio.Group>
      <Input.TextArea
        className="correction-text"
        rows={3}
        maxLength={120}
        value={text}
        onChange={(event) => setText(event.target.value)}
        placeholder="一句话就行，例如：这类我看不懂"
      />
    </Modal>
  )
}
