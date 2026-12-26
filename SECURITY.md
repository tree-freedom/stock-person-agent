# 安全策略

## 报告漏洞

请不要在公开 issue 里贴漏洞细节或凭据。优先用 GitHub 仓库的 Security Advisories（私密漏洞报告）联系维护者。

报告里请勿包含任何真实的 API Key、飞书凭据、cookie 或生产数据库内容。

## 部署注意

- 公网暴露必须开启应用内登录（`AUTH_ENABLED=true` 并配置 `AUTH_OWNER_USERNAME` / `AUTH_OWNER_PASSWORD`）；访客会路由到只读示例库。
- `.env`、`data/`、`feishu_credentials.json`、评测产物都不要提交到 Git；模板见 `.env.example`。
- 通知里的链接由 `APP_BASE_URL` 生成，公网部署请使用 HTTPS。
- 模型与数据源凭据只放环境变量或外部密钥服务，不要写进代码、测试或 issue。

## 支持范围

项目处于早期阶段，只对最新 `main` 分支提供安全修复。
