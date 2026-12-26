# Changelog

本文件的显著变更格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [Unreleased]

### Added

- README 徽章、目录、英文简介与界面截图（合成示例数据）。
- `.editorconfig`、`.gitattributes`、`CODEOWNERS`，以及 tag 触发的 GHCR 镜像发布 workflow。
- `frontend/package.json` 增加 `engines.node >= 20`。

### Changed

- 升级 CI actions（`checkout` v7、`setup-python` v7、`setup-node` v7）与前端依赖（含 `vite` 8）。
- `deploy/docker-compose.yml` 写明相对路径以 `deploy/` 为基准；清理源码与测试注释里的个人线上痕迹。

## [0.1.0] - 2026-12-26

首个公开版本。

### Added

- A 股 / 港股研究工作台：自选股、公告下载与缓存、带证据和情景的研报、催化与到价提醒、定时监控与多渠道通知。
- 连接中心：模型服务、飞书 / 企业微信 / 通用 Webhook 通知与 iFinD 统一在设置页配置，密钥不回显。
- 可选单账号登录（`AUTH_ENABLED=true`）与单机免登录模式。
- 隐私说明 `PRIVACY.md`、第三方依赖许可清单 `THIRD_PARTY_NOTICES.md`、数据来源与使用声明。
- 研报页免责声明与全局合规提示、安全响应头、登录失败限流。
- 社区文件：`CONTRIBUTING.md`、`CODE_OF_CONDUCT.md`、issue / PR 模板和 Dependabot 配置。

### Changed

- 项目主名统一为 `stock-person-agent`（原 `stock-agent` / `AlphaDesk`）；Python 包名、前端包名、界面标题与通知来源标识同步更新，命令行入口保留 `stock-agent` / `stock-agent-eval`。
- Docker 镜像默认以非 root 用户运行，内置 `HEALTHCHECK`；pip / npm 源改为 build-arg，默认官方源。

[Unreleased]: https://github.com/tree-freedom/stock-person-agent/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/tree-freedom/stock-person-agent/releases/tag/v0.1.0
