# 安全策略

## 报告漏洞

请不要在公开 issue 里贴漏洞细节或凭据。优先用 GitHub 仓库的 Security Advisories（私密漏洞报告）联系维护者。

报告里请勿包含任何真实的 API Key、飞书凭据、cookie 或生产数据库内容。

## 部署注意

- 公网暴露必须开启应用内单账号登录（`AUTH_ENABLED=true` 并配置 `AUTH_USERNAME` / `AUTH_PASSWORD`；兼容旧变量名 `AUTH_OWNER_USERNAME` / `AUTH_OWNER_PASSWORD`），并通过反向代理开启 HTTPS。默认 `AUTH_ENABLED=false` 只适合本机自用。
- `.env`、`data/`、`feishu_credentials.json`、评测产物都不要提交到 Git；模板见 `.env.example`。
- 通知里的链接由 `APP_BASE_URL` 生成，公网部署请使用 HTTPS。
- 模型与数据源凭据只放环境变量或外部密钥服务，不要写进代码、测试或 issue。
- 连接中心的「测试」会让服务端向你所填的 URL 发请求（Webhook 或模型网关）；公网部署请开启登录、限制主机 / 容器可访问的内网地址与出站范围，不要把管理接口暴露给不可信用户。
- `data/connections.json`、`data/feishu_credentials.json` 和数据库文件以本机明文保存（凭据文件权限 `0600`），项目不做静态加密；请保护好宿主机、数据卷和备份。
- 登录接口对同一来源 IP 连续失败做限流（5 次 / 5 分钟，超限返回 429）；经过反向代理后所有请求可能来自同一 IP，需要时可在代理层再做限流。

## 支持范围

项目处于早期阶段，只对最新 `main` 分支提供安全修复。
