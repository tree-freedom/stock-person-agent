import { useEffect, useRef, useState } from 'react'
import { Alert, Button, Modal, QRCode, Result, Skeleton, Space, Typography, message } from 'antd'
import { CheckCircleOutlined, LinkOutlined, ReloadOutlined, ScanOutlined } from '@ant-design/icons'
import dayjs from 'dayjs'
import { api } from '../api'
import type { FeishuConnectSession } from '../types'

interface Props {
  open: boolean
  onClose: () => void
  onConnected: () => void
}

export default function FeishuConnectModal({ open, onClose, onConnected }: Props) {
  const [session, setSession] = useState<FeishuConnectSession | null>(null)
  const [error, setError] = useState('')
  const starting = useRef(false)
  const completed = useRef(false)

  const start = async () => {
    if (starting.current) return
    starting.current = true
    setSession(null)
    setError('')
    completed.current = false
    try {
      setSession(await api.connectFeishu())
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : '无法创建飞书连接')
    } finally {
      starting.current = false
    }
  }

  useEffect(() => {
    if (open && !session && !error) void start()
    if (!open) {
      setSession(null)
      setError('')
      completed.current = false
    }
  }, [open])

  useEffect(() => {
    if (!open || !session?.session_id || ['connected', 'expired', 'failed'].includes(session.status)) return
    const timer = window.setInterval(async () => {
      try {
        const next = await api.feishuConnectStatus(session.session_id)
        setSession(next)
        if (next.status === 'connected' && !completed.current) {
          completed.current = true
          message.success('飞书扫码连接成功')
          onConnected()
        }
      } catch (reason) {
        setError(reason instanceof Error ? reason.message : '查询授权状态失败')
      }
    }, 1500)
    return () => window.clearInterval(timer)
  }, [open, session?.session_id, session?.status, onConnected])

  const retry = () => {
    setSession(null)
    setError('')
    void start()
  }

  return (
    <Modal title={<Space><ScanOutlined />扫码连接飞书</Space>} open={open} onCancel={onClose} footer={null} width={460} destroyOnHidden>
      <div className="feishu-connect">
        {!session && !error && <Skeleton active paragraph={{ rows: 4 }} />}
        {error && <Result status="error" title="连接初始化失败" subTitle={error} extra={<Button icon={<ReloadOutlined />} onClick={retry}>重新尝试</Button>} />}
        {session?.status === 'starting' && <Skeleton active paragraph={{ rows: 4 }} />}
        {session?.status === 'waiting_scan' && session.qr_url && (
          <>
            <Typography.Title level={4}>使用飞书扫码确认</Typography.Title>
            <Typography.Paragraph type="secondary">飞书将为你的股票研究助手创建应用，并自动配置机器人消息权限。</Typography.Paragraph>
            <div className="feishu-qr"><QRCode value={session.qr_url} size={224} errorLevel="M" /></div>
            <Typography.Text type="secondary">二维码有效至 {session.expires_at ? dayjs(session.expires_at).format('HH:mm:ss') : '10 分钟后'}</Typography.Text>
            <Button type="link" icon={<LinkOutlined />} href={session.qr_url} target="_blank">无法扫码？在浏览器中打开</Button>
            <Alert type="info" showIcon title="凭证只保存在本机" description="App Secret 不会发送到浏览器，也不会写入代码仓库。" />
          </>
        )}
        {session?.status === 'connected' && (
          <Result status="success" icon={<CheckCircleOutlined />} title="飞书已经连接" subTitle={`应用 ${session.app_id} 已可接收研究提醒`} extra={<Button type="primary" onClick={onClose}>完成</Button>} />
        )}
        {session && ['expired', 'failed'].includes(session.status) && (
          <Result status="warning" title={session.status === 'expired' ? '二维码已过期' : '授权未完成'} subTitle={session.error || '请重新生成二维码'} extra={<Button icon={<ReloadOutlined />} onClick={retry}>重新生成</Button>} />
        )}
      </div>
    </Modal>
  )
}
