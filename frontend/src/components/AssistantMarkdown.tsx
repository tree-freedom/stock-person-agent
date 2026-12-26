import { memo } from 'react'
import Markdown, { type Components } from 'react-markdown'
import remarkBreaks from 'remark-breaks'
import remarkGfm from 'remark-gfm'

// 白名单：够助理回答用（段落/强调/列表/引用/标题/行内代码/链接/表格），不放原始 HTML 与 h5-h6
const ALLOWED_ELEMENTS = [
  'p', 'br', 'strong', 'em', 'del', 'code', 'pre', 'ul', 'ol', 'li', 'blockquote', 'hr',
  'a', 'table', 'thead', 'tbody', 'tr', 'th', 'td', 'h2', 'h3', 'h4',
]

const COMPONENTS: Components = {
  a: ({ href, children }) => (
    <a href={href} target="_blank" rel="noopener noreferrer">
      {children}
    </a>
  ),
  table: ({ children }) => (
    <div className="assistant-md-table-wrap">
      <table>{children}</table>
    </div>
  ),
}

/** 只放行 http(s) 链接；javascript: / data: 之类一律清空。 */
function safeUrl(url: string): string {
  return /^https?:\/\//i.test(url) ? url : ''
}

function AssistantMarkdownInner({ content }: { content: string }) {
  return (
    <div className="assistant-md">
      <Markdown
        remarkPlugins={[remarkGfm, remarkBreaks]}
        allowedElements={ALLOWED_ELEMENTS}
        unwrapDisallowed
        skipHtml
        urlTransform={safeUrl}
        components={COMPONENTS}
      >
        {content}
      </Markdown>
    </div>
  )
}

/** 助理回答的 Markdown 渲染：白名单元素、禁原始 HTML、链接新窗口打开；历史消息靠 memo 不重渲染。 */
export default memo(AssistantMarkdownInner)
