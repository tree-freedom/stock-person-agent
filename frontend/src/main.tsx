import React from 'react'
import ReactDOM from 'react-dom/client'
import { BrowserRouter } from 'react-router-dom'
import { App as AntApp, ConfigProvider, theme as antdTheme } from 'antd'
import zhCN from 'antd/locale/zh_CN'
import dayjs from 'dayjs'
import 'dayjs/locale/zh-cn'
import './styles.css'
import App from './App'
import { AuthProvider } from './auth'

dayjs.locale('zh-cn')

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <ConfigProvider
      locale={zhCN}
      theme={{
        algorithm: antdTheme.darkAlgorithm,
        token: {
          colorPrimary: '#4F6AE8',
          colorInfo: '#7E97FF',
          colorLink: '#7E97FF',
          colorLinkHover: '#A3B6FF',
          colorSuccess: '#2FE0A5',
          colorWarning: '#F0B24A',
          colorError: '#FF6B75',
          colorBgLayout: '#070B12',
          colorBgContainer: '#0D141E',
          colorBgElevated: '#121C29',
          colorBgSpotlight: '#182536',
          colorText: '#EAF1FB',
          colorTextSecondary: '#B9C7DA',
          colorTextTertiary: '#8A9BB2',
          colorTextQuaternary: '#7A8CA6',
          colorTextPlaceholder: '#8A9BB2',
          colorBorder: 'rgba(148, 178, 220, 0.20)',
          colorBorderSecondary: 'rgba(148, 178, 220, 0.10)',
          colorFillSecondary: 'rgba(148, 178, 220, 0.10)',
          colorFillTertiary: 'rgba(148, 178, 220, 0.07)',
          colorFillQuaternary: 'rgba(148, 178, 220, 0.04)',
          borderRadius: 8,
          borderRadiusLG: 14,
          borderRadiusSM: 7,
          controlHeight: 36,
          fontFamily: 'Inter, -apple-system, BlinkMacSystemFont, "PingFang SC", "HarmonyOS Sans SC", sans-serif',
        },
        components: {
          Layout: { siderBg: '#05080E', headerBg: '#05080E', bodyBg: '#070B12' },
          Card: { headerBg: 'transparent' },
          Table: {
            headerBg: '#0A111B',
            headerColor: '#8A9BB2',
            rowHoverBg: 'rgba(126, 151, 255, 0.08)',
            borderColor: 'rgba(148, 178, 220, 0.10)',
            headerSplitColor: 'transparent',
          },
          Segmented: {
            trackBg: '#070B12',
            itemColor: '#8A9BB2',
            itemHoverColor: '#EAF1FB',
            itemSelectedBg: '#182536',
            itemSelectedColor: '#EAF1FB',
            trackPadding: 3,
          },
          Tabs: {
            itemColor: '#8A9BB2',
            itemHoverColor: '#EAF1FB',
            itemSelectedColor: '#EAF1FB',
            inkBarColor: '#7E97FF',
          },
          Modal: { contentBg: '#0D141E', headerBg: '#0D141E', footerBg: 'transparent' },
          Input: {
            colorBgContainer: '#0A111B',
            activeBorderColor: '#7E97FF',
            hoverBorderColor: 'rgba(126, 151, 255, 0.55)',
            activeShadow: '0 0 0 3px rgba(126, 151, 255, 0.16)',
          },
          InputNumber: {
            colorBgContainer: '#0A111B',
            activeBorderColor: '#7E97FF',
            hoverBorderColor: 'rgba(126, 151, 255, 0.55)',
            activeShadow: '0 0 0 3px rgba(126, 151, 255, 0.16)',
          },
          Select: { colorBgContainer: '#0A111B', optionSelectedBg: 'rgba(126, 151, 255, 0.16)' },
          Switch: { colorPrimary: '#4F6AE8', colorPrimaryHover: '#6B4FE0' },
          Collapse: { headerBg: 'transparent', contentBg: 'transparent' },
          Pagination: {
            itemBg: 'transparent',
            itemActiveBg: 'rgba(126, 151, 255, 0.16)',
            itemLinkBg: 'transparent',
          },
          Dropdown: { colorBgElevated: '#121C29' },
          Tooltip: { colorBgSpotlight: '#182536' },
        },
      }}
    >
      <AntApp>
        {/* 与 vite base 对齐：挂在子路径时路由也必须带同一前缀 */}
        <BrowserRouter basename={import.meta.env.BASE_URL.replace(/\/$/, '') || '/'}>
          <AuthProvider>
            <App />
          </AuthProvider>
        </BrowserRouter>
      </AntApp>
    </ConfigProvider>
  </React.StrictMode>,
)
